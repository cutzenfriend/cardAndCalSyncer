"""Exercise the pinned sync engine, not a mock of its action planner."""
import unittest
from contact_guard import protect, digest
from vdirsyncer.storage.memory import MemoryStorage
from vdirsyncer.sync import SqliteStatus, sync
from vdirsyncer.vobject import Item


def card(uid, name="Profile"):
    return Item(f"BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\nEND:VCARD\r\n")


class LoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_profile(self):
        apple, google, status = MemoryStorage(), MemoryStorage(), SqliteStatus()
        self.addCleanup(status.close)
        # Simulated profile owner restores the card if the sync deletes it.
        # Google assigns a server UID and changes the resource URL after PUT.
        events = []
        for i in range(500):
            with protect():
                if not any(k.startswith("apple") for k in apple.items):
                    await apple.upload(card(f"apple{i}"))
                before = set(apple.items), set(google.items)
                await sync(apple, google, status, conflict_resolution="a wins")
                events.append((len(set(google.items)-before[1]), len(set(apple.items)-before[0]),
                               len(before[0]-set(apple.items))))
                for key in list(google.items):
                    if key.startswith("apple"):
                        google.items.pop(key)
                        await google.upload(card(f"google{i}"))
        self.assertEqual(events, [(1, 0, 0)] + [(0, 0, 0)] * 499)
        self.assertEqual((len(apple.items), len(google.items)), (1, 1))
    async def test_changed_url_and_format_and_restart(self):
        import tempfile
        from pathlib import Path
        apple, google, status = MemoryStorage(), MemoryStorage(), SqliteStatus()
        self.addCleanup(status.close)
        await apple.upload(card("a"))
        await sync(apple, google, status, conflict_resolution="a wins")
        google.items.clear()
        await google.upload(Item(card("g").raw.replace("FN:", "X-EXTRA:1\r\nFN:")))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "guard.json"
            for i in range(2):
                with protect(path, {digest("google", "a", "Profile")} if not i else set()) as held:
                    await sync(apple, google, status, conflict_resolution="a wins")
                self.assertEqual(set(apple.items), {"a"})
                self.assertEqual(set(google.items), {"g"})
                self.assertTrue(held)
                self.assertNotIn("Profile", path.read_text())
                await google.update("g", card("g", "Renamed"), google.items["g"][0])

    async def test_same_href_new_uid_and_unrelated_namesake(self):
        apple, google, status = MemoryStorage(), MemoryStorage(), SqliteStatus()
        self.addCleanup(status.close)
        await apple.upload(card("a"))
        await sync(apple, google, status)
        await google.update("a", card("g", "Changed"), google.items["a"][0])
        await google.upload(card("namesake"))
        with protect(recent={digest("google", "a", "Profile")}) as held:
            await sync(apple, google, status)
        self.assertEqual(held, {"a", "g"})
        self.assertEqual(set(apple.items), {"a", "namesake"})

    async def test_normal_changes_and_conflict(self):
        apple, google, status = MemoryStorage(), MemoryStorage(), SqliteStatus()
        self.addCleanup(status.close)
        await apple.upload(card("a"))
        await google.upload(card("b"))
        with protect() as held:
            await sync(apple, google, status, conflict_resolution="a wins")
            self.assertEqual(set(google.items), {"a", "b"})
            self.assertEqual(set(apple.items), {"a", "b"})
            for store, title in [(apple, "Winner"), (google, "Other")]:
                await store.update("a", card("a", title), store.items["a"][0])
            await google.update("b", card("b", "Renamed"), google.items["b"][0])
            await sync(apple, google, status, conflict_resolution="a wins")
            self.assertIn("Winner", google.items["a"][1].raw)
            self.assertIn("Renamed", apple.items["b"][1].raw)
            await apple.delete("a", apple.items["a"][0])
            await apple.upload(card("c", "Unrelated"))
            await sync(apple, google, status)
            self.assertEqual(set(google.items), {"b", "c"})
            self.assertFalse(held)


class RunnerTest(unittest.IsolatedAsyncioTestCase):
    async def test_real_command_selection_and_empty_side(self):
        from unittest.mock import Mock, AsyncMock, patch
        import runner
        from db import Database
        import tempfile
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Database(tmp.name + "/runs.db")
        self.addCleanup(db._conn.close)
        store = Mock()
        pair = dict(a="aa", b="gg", service="contacts", collections=[["book", "A", "B"]])
        cfg = dict(accounts={"aa": {"kind": "icloud"}, "gg": {"kind": "google"}},
                   pairs={"pair": pair})
        store.get.return_value = cfg
        job = runner.Runner(db, store)
        job._write_conf = Mock()
        job._exec = AsyncMock(return_value=(1, ["error: Storage was completely emptied"]))
        with patch.object(runner.clear_mod, "_reset_sync_status") as reset:
            await job.run_sync("pair", "book", "manual")
            reset.assert_not_called()
        self.assertEqual(job._exec.await_count, 1)
        self.assertTrue(job._exec.call_args.args[0][1].endswith("contact_guard.py"))
        cfg["alerts"] = {"apprise_urls": ["test"]}
        with patch.object(runner.alerts, "notify") as notify:
            job._exec.return_value = (0, ["warning: New contact UID loop detected; affected cards held for review."])
            await job.run_sync("pair", "book", "manual")
            job._exec.return_value = (0, ["warning: Contact UID guard held 2 action(s)"])
            await job.run_sync("pair", "book", "manual")
            notify.assert_called_once()
            self.assertEqual(notify.call_args.kwargs["kind"], "warning")
            notify.reset_mock()
            with patch.object(job, '_record_outcome') as outcome:
                for prefix in ('New contact ETag hold', 'Contact ETag hold'):
                    job._exec.return_value = (0, ['warning: ' + prefix + ': 1 provider record held'])
                    await job.run_sync('pair', 'book', 'manual')
                notify.assert_called_once()
                self.assertIn('ETag', notify.call_args.args[1])
                outcome.assert_not_called()
            notify.side_effect = OSError("notification unavailable")
            job._exec.return_value = (0, ["warning: New contact UID loop detected"])
            result = await job.run_sync("pair", "book", "manual")
            self.assertEqual(result["status"], "success")
            self.assertIn("New contact UID loop", db.get_run(result["run_id"])["log"])
        job._exec.return_value = (0, [])
        for kind, service, direction in [("google", "calendar", "both"),
                                         ("google", "contacts", "a_to_b"),
                                         ("caldav", "contacts", "both")]:
            cfg["accounts"]["gg"]["kind"] = kind
            pair.update(service=service, direction=direction)
            await job.run_sync("pair", "book", "manual")
            self.assertEqual(job._exec.call_args.args[0][0], "vdirsyncer")

class CommandTest(unittest.TestCase):
    def test_invalid_quarantine_stops_before_writes(self):
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "guard.json"
            path.write_text('["' + 'z' * 64 + '"]')
            with self.assertRaises(ValueError):
                with protect(path):
                    self.fail("Invalid quarantine was ignored")

    def test_subprocess_with_real_files(self):
        import os
        import subprocess
        import sys
        import tempfile
        from pathlib import Path
        from contact_guard import command
        from db import Database
        from runner import _now
        db = Database(":memory:")
        self.addCleanup(db._conn.close)
        rid = db.start_run("sync", "p", "manual", _now(), collection="book")
        db.add_activity(rid, _now(), dict(ident="one", action="create", title="Profile",
                                         dst_kind="google"))
        db.finish_run(rid, status="success", finished_at=_now(), rc=0, n_create=1,
                      n_update=0, n_delete=0, n_errors=0, log="")
        self.assertFalse(db.contact_creations("p", "other"))
        cfg = dict(accounts={"a": dict(kind="google"), "b": dict(kind="icloud")},
                   pairs={"p": dict(service="contacts", a="a", b="b",
                                    collections=[["book", "book", "book"]])})
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            env = dict(os.environ)
            cmd = command(cfg, "p", "book", db, env, root)
            conf = root / "config"
            conf.write_text(f'[general]\nstatus_path = "{root}/status"\n'
                            '[pair p]\na = "aa"\nb = "bb"\ncollections = ["book"]\n'
                            'conflict_resolution = "b wins"\n' + ''.join(
                            f'[storage {s}]\ntype = "filesystem"\npath = "{root}/{s}"\nfileext = ".vcf"\n'
                            for s in ("aa", "bb")))
            conf.chmod(0o600)
            google, apple = root / "aa/book", root / "bb/book"
            for path in (google, apple):
                path.mkdir(parents=True)
            def run(args):
                result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stderr
            run([str(Path(sys.executable).with_name("vdirsyncer")), "-c", str(conf), "discover", "p"])
            args = cmd + ["-v", "INFO", "-c", str(conf), "sync", "p"]
            (apple / "one.vcf").write_text(card("one").raw)
            run(args)
            next(google.glob("*.vcf")).unlink()
            (google / "two.vcf").write_text(card("two").raw.replace("FN:", "NOTE:x\r\nFN:"))
            (apple / "friend.vcf").write_text(card("friend", "Friend").raw)
            # A previous creation in the opposite direction is not evidence.
            self.assertIn(digest("google", "one", "Profile"), env["CACS_GUARD_RECENT"])
            self.assertNotIn(digest("icloud", "one", "Profile"), env["CACS_GUARD_RECENT"])
            self.assertIn("New contact UID", run(args))
            self.assertIn("held 2", run(args))
            for path, uid in [(apple, "one"), (google, "two")]:
                self.assertEqual({Item(f.read_text()).uid for f in path.glob("*.vcf")}, {uid, "friend"})
