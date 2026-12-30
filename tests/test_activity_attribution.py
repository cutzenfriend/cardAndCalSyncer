import tempfile
import unittest
from itertools import product
from unittest.mock import AsyncMock, Mock, patch

import enrich
from db import Database
from runner import Runner
from store import ConfigStore, storage_name


class AttributionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = ConfigStore(tmp.name + "/config.json")
        self.store.replace("accounts", {
            "shared": dict(name="Shared", kind="icloud"),
            "first": dict(name="First", kind="caldav"),
            "second": dict(name="Second", kind="google"),
        })
        self.db = Database(tmp.name + "/runs.db")
        self.addCleanup(self.db._conn.close)

    def configure(self, service, reverse, shared_a, other_id):
        def pair(source, short, dest):
            a, b = ("shared", source) if shared_a else (source, "shared")
            ids = [dest, source] if shared_a else [source, dest]
            return dict(name=source.upper(), service=service, a=a, b=b,
                        collections=[[short, *ids]], labels={short: short.title()})

        pairs = {"one": pair("first", "uuid", other_id),
                 "two": pair("second", "work", "uuid")}
        self.store.replace("pairs", dict(reversed(pairs.items())) if reverse else pairs)
        return storage_name("shared", service)

    def test_exact_id_beats_short_globally(self):
        for reverse, side in product((False, True), repeat=2):
            dest = self.configure("calendar", reverse, side, "other")
            info = self.store.resolve_dest(dest, "uuid")
            self.assertEqual((info["pair_id"], info["collection_short"]), ("two", "work"))

    def test_no_guess_on_shared_storage(self):
        dest = self.configure("contacts", False, True, "uuid")
        for key in ("uuid", "missing", None, ""):
            with self.subTest(key=key):
                self.assertIsNone(self.store.resolve_dest(dest, key))
        self.assertIsNone(self.store.resolve_dest("unknown", "work"))

    def test_short_without_labels_and_single_storage_fallback(self):
        dest = self.configure("contacts", False, False, "other")
        pairs = self.store.get()["pairs"]
        del pairs["two"]["labels"]
        self.store.replace("pairs", pairs)
        self.assertEqual(self.store.resolve_dest(dest, "work")["pair_id"], "two")
        del pairs["one"]
        self.store.replace("pairs", pairs)
        self.assertEqual(self.store.resolve_dest(dest, "unknown")["collection_short"], "unknown")
        self.assertEqual(self.store.resolve_dest(dest)["pair_id"], "two")

    async def test_runner_attributes_actions_skips_and_titles_to_executed_mapping(self):
        job = Runner(self.db, self.store)
        job._write_conf = Mock()
        for service, reverse, side, other_id in product(
                ("contacts", "calendar"), (False, True), (False, True), ("other", "uuid")):
            with self.subTest(service=service, reverse=reverse, side=side, other=other_id):
                dest = self.configure(service, reverse, side, other_id)
                source = storage_name("second", service)
                job._exec = AsyncMock(return_value=(0, [
                    f"Copying (uploading) item new to {dest}/uuid",
                    f"Copying (updating) item edited to {source}/second",
                    f"Deleting item gone from {dest}/unknown",
                    f"Copying (uploading) item failed to {dest}/uuid",
                    "error: Unknown error occurred for two/work: Not Found",
                ]))
                storage = Mock()
                storage.get = AsyncMock(return_value=(Mock(raw="BEGIN:VCARD\nFN:Example\nEND:VCARD"), "etag"))
                with patch.object(enrich, "_hrefs", return_value=("a", "b")) as hrefs, \
                     patch.object(enrich, "_collection_deltas", return_value={}), \
                     patch("vdirsyncer.cli.utils.storage_instance_from_config", AsyncMock(return_value=storage)):
                    result = await job.run_sync("two", "work", "manual")
                self.assertEqual(result["status"], "success")
                rows = {r["action"]: r for r in self.db.run_activities(result["run_id"])}
                self.assertEqual(set(rows), {"create", "update", "delete", "skip"})
                for action, row in rows.items():
                    self.assertEqual((row["pair"], row["collection"], row["collection_label"]),
                                     ("SECOND", "work", "Work"), action)
                    self.assertEqual((row["src_name"], row["dst_name"]),
                                     ("Shared", "Second") if action == "update" else ("Second", "Shared"))
                self.assertEqual([c.args for c in hrefs.call_args_list],
                                 [("two", "work", "new"), ("two", "work", "edited")])
                if service == "contacts":
                    history = self.db.contact_creations("two", "work")
                    self.assertEqual(tuple(history[0]), ("icloud", "new", "Example"))
                    self.assertFalse(self.db.contact_creations("one", "uuid"))

    async def test_resolve_names_does_not_mix_uid_history_across_runs(self):
        self.configure("contacts", False, True, "uuid")
        job = Runner(self.db, self.store)
        job._write_conf = Mock()
        job._exec = AsyncMock(return_value=(0, ["Copying (uploading) item same to acc_shared_card/uuid"]))
        with patch.object(enrich, "_hrefs", return_value=(None, None)), \
             patch.object(enrich, "_collection_deltas", return_value={}):
            await job.run_sync("one", "uuid", "manual")
            await job.run_sync("two", "work", "manual")

            # A whole-pair legacy run has no mapping key. Only backfill its
            # unambiguous aliases, not an ID shared by another mapping.
            pairs = self.store.get()["pairs"]
            pairs["two"]["collections"].append(["home", "uuid", "other"])
            self.store.replace("pairs", pairs)
            legacy = self.db.start_run("sync", "two", "manual", "2025-01-01")
            for key in ("uuid", "second"):
                self.db.add_activity(legacy, "2025-01-01", dict(action="skip", ident="same", collection=key))

            async def listing():
                yield "href", "etag"

            storage = Mock(list=listing)
            item = Mock(uid="same", raw="BEGIN:VCARD\nFN:Second only\nEND:VCARD")
            storage.get = AsyncMock(return_value=(item, "etag"))
            with patch("vdirsyncer.cli.utils.storage_instance_from_config", AsyncMock(return_value=storage)):
                result = await job.resolve_names("two", "work")
        self.assertEqual(result, {"resolved": 2, "errors": []})
        self.assertEqual({r["collection"]: r["title"] for r in self.db.run_activities(legacy)},
                         {"uuid": None, "second": "Second only"})
        self.assertFalse(self.db.contact_creations("one", "uuid"))
        self.assertEqual(self.db.contact_creations("two", "work")[0]["title"], "Second only")

    async def test_runner_uses_snapshot_when_configuration_changes(self):
        dest = self.configure("contacts", False, True, "uuid")
        job = Runner(self.db, self.store)
        job._write_conf = Mock()

        async def execute(*args):
            self.store.replace("pairs", {})
            return 0, [f"Copying (uploading) item new to {dest}/uuid"]

        job._exec = execute
        with patch.object(enrich, "_hrefs", return_value=(None, None)) as hrefs, \
             patch.object(enrich, "_collection_deltas", return_value={}):
            result = await job.run_sync("two", "work", "manual")
        row, = self.db.run_activities(result["run_id"])
        self.assertEqual((row["pair"], row["collection"]), ("SECOND", "work"))
        hrefs.assert_called_once_with("two", "work", "new")

    def test_display_labels_are_only_a_unique_fallback(self):
        dest = self.configure("calendar", False, True, "other")
        pairs = self.store.get()["pairs"]
        pairs["one"]["labels"]["uuid"] = "uuid"
        self.store.replace("pairs", pairs)
        self.assertEqual(self.store.resolve_dest(dest, "uuid")["pair_id"], "two")
        self.assertEqual(self.store.resolve_dest(dest, "Work")["collection_short"], "work")
        pairs["one"]["labels"]["uuid"] = "Work"
        self.store.replace("pairs", pairs)
        self.assertIsNone(self.store.resolve_dest(dest, "Work"))
