import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import incidents


class IncidentTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "history.db"
        self.cfg = {
            "alerts": {"apprise_urls": ["mock://local"]},
            "accounts": {"a": {"name": "Privat"}, "b": {"name": "Büro"}},
            "pairs": {"p": {"name": "Meine Kalender", "a": "a", "b": "b",
                            "labels": {"x": "Sport", "y": "Reisen"},
                            "collections": [["x", "abc", "def"], ["y", "ghi", "jkl"]]}},
        }
        self.notify = self.enterContext(patch("alerts.notify", return_value=True))
        incidents.init(self.db)

    def record(self, run, status="failed", reason="HTTP 401", *, pair="p", cal="x", at=0):
        incidents.record(self.db, self.cfg, pair, cal, run, status, reason, now=at)

    def test_first_failure_names_calendar_and_both_accounts(self):
        self.record(12)
        self.notify.assert_called_once()
        urls, title, body = self.notify.call_args.args
        self.assertEqual(urls, ["mock://local"])
        self.assertEqual(self.notify.call_args.kwargs["kind"], "failure")
        for part in ("Privat", "Büro", "Sport", "HTTP 401", "#12"):
            self.assertIn(part, title + body)

    def test_only_matching_success_closes_once_even_after_rename(self):
        self.cfg["pairs"]["q"] = dict(self.cfg["pairs"]["p"])
        self.record(1)
        self.record(2, "success", cal="y")
        self.record(3, pair="q")
        for status in ("aborted", "skipped", "partial", "cancelled", "running"):
            self.record(4, status)
        self.assertEqual(self.notify.call_count, 2)
        self.cfg["pairs"]["p"]["labels"]["x"] = "Training"
        self.record(5, "success_retry", None, at=3600)
        self.record(6, "success")
        self.assertEqual(self.notify.call_count, 3)
        body = self.notify.call_args.args[2]
        for part in ("Training", "#5", "HTTP 401", "1h"):
            self.assertIn(part, body)
        self.record(7, "success", pair="q")
        self.assertEqual(self.notify.call_count, 4)
        self.assertEqual(self.notify.call_args.kwargs["kind"], "success")

    def test_change_in_cause_not_run_or_timestamp_triggers_alert(self):
        self.record(1, reason="2026-12-28T13:00:00Z run #1 HTTP 401")
        self.record(2, reason="2026-12-28T13:10:00Z run #2 HTTP 401", at=600)
        self.assertEqual(self.notify.call_count, 1)
        self.record(3, reason="2026-12-28T13:11:00Z run #3 HTTP 403", at=660)
        self.record(3, reason="2026-12-28T13:11:00Z run #3 HTTP 403", at=660)
        self.assertEqual(self.notify.call_count, 2)
        self.record(4, "success", at=720)
        body = self.notify.call_args.args[2]
        for part in ("HTTP 403", "12m", "Failed runs: 3"):
            self.assertIn(part, body)

    def test_reminders_survive_pruning_restart_and_interval_change(self):
        self.record(1)
        self.record(2, at=300)
        with sqlite3.connect(self.db) as db:
            db.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY)")
            db.execute("INSERT INTO runs VALUES (2)")
            db.execute("DELETE FROM runs")
        db.close()
        incidents.init(self.db)
        incidents.remind(self.db, self.cfg, now=21599)
        self.assertEqual(self.notify.call_count, 1)
        incidents.remind(self.db, self.cfg, now=21600)
        self.assertEqual(self.notify.call_count, 2)
        self.assertIn("#2", self.notify.call_args.args[2])
        incidents.init(self.db)
        self.cfg["alerts"]["reminder_hours"] = 1
        incidents.remind(self.db, self.cfg, now=25199)
        self.assertEqual(self.notify.call_count, 2)
        incidents.remind(self.db, self.cfg, now=25200)
        incidents.remind(self.db, self.cfg, now=25200)
        self.assertEqual(self.notify.call_count, 3)

    def test_independent_switches_track_state_while_silent(self):
        settings = self.cfg["alerts"]
        settings["on_failure"] = False
        self.record(1)
        incidents.remind(self.db, self.cfg, now=24000)
        self.notify.assert_not_called()
        self.record(2, "success", at=24001)
        self.notify.assert_called_once()
        self.assertEqual(self.notify.call_args.kwargs["kind"], "success")
        settings.update(on_failure=True, on_recovery=False, on_drift=False)
        self.record(3, reason=None, at=25000)
        self.record(4, "success", at=25001)
        settings["on_recovery"] = True
        incidents.remind(self.db, self.cfg, now=50000)
        self.record(5, "success", at=50001)
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(self.notify.call_args.kwargs["kind"], "failure")
        settings["apprise_urls"] = []
        self.record(6, at=50002)
        incidents.remind(self.db, self.cfg, now=80000)
        self.record(7, "success", at=80001)
        self.assertEqual(self.notify.call_count, 2)

    def test_replayed_older_run_cannot_close_or_recount_current_failure(self):
        self.record(7)
        self.record(8)
        self.record(7)
        self.record(6, "success")
        self.assertEqual(self.notify.call_count, 1)
        self.record(9, "success")
        self.assertIn("Failed runs: 2", self.notify.call_args.args[2])

    def test_removed_mapping_gets_no_reminder_but_is_not_resolved(self):
        self.record(1)
        pair = self.cfg["pairs"]["p"]
        original = pair["collections"].pop(0)
        incidents.remind(self.db, self.cfg, now=21600)
        self.notify.assert_called_once()
        pair["collections"].append(original)
        incidents.remind(self.db, self.cfg, now=21660)
        self.assertEqual(self.notify.call_count, 2)

    def test_change_resets_reminder_only_for_that_calendar(self):
        self.record(1)
        self.record(1, cal="y")
        self.record(2, reason="Timeout", at=3600)
        self.notify.reset_mock()
        incidents.remind(self.db, self.cfg, now=21600)
        self.notify.assert_called_once()
        self.assertIn("Reisen", self.notify.call_args.args[2])
        incidents.remind(self.db, self.cfg, now=25200)
        self.assertEqual(self.notify.call_count, 2)
        self.assertIn("Timeout", self.notify.call_args.args[2])
