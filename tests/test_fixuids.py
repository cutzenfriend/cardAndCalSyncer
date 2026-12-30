import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from vdirsyncer.storage.dav import Item
from vdirsyncer.exceptions import NotFoundError

import fixuids


def event(uid, title="Example"):
    return Item(f"BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nUID:{uid}\r\nSUMMARY:{title}"
                "\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")


class Calendar:
    def __init__(self):
        self.data = {"old": (event("a" * 80), '"1"')}
        self.uploads = []
        self.deletes = []
        self.reads = []
        self.fail = None

    async def list(self):
        for href, (_, etag) in list(self.data.items()):
            yield href, etag

    async def get(self, href):
        self.reads.append(href)
        if href not in self.data:
            raise NotFoundError(href)
        return self.data[href]

    async def upload(self, item):
        self.uploads.append(item.uid)
        self.data["server-name"] = (item, '"2"')
        return "server-name", None

    async def delete(self, href, etag):
        self.deletes.append((href, etag))
        if self.fail == "delete":
            raise TimeoutError("sensitive message")
        assert self.data[href][1] == etag
        del self.data[href]


class Repairs(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "test.db"
        self.cal = Calendar()
        self.cals = {"one": self.cal, "two": Calendar()}
        self.store = Mock()
        self.store.get.return_value = {
            "pairs": {"p": {"a": "A", "b": "B", "collections": [[k,k,k] for k in self.cals]}},
            "accounts": {"A": {}, "B": {}}}
        self.enterContext(patch("enrich._collection_deltas", return_value={
            k: ({"url": k, "collection": k}, {"url": k, "collection": k}) for k in self.cals}))

        async def open_storage(config, create, *, connector):
            self.assertFalse(create)
            return self.cals[config["url"]]
        self.enterContext(patch("vdirsyncer.cli.utils.storage_instance_from_config", open_storage))

    async def fix(self, token=None, execute=True, collection="one", threshold=50):
        return await fixuids.run_fix(self.store, "p", "a", collection, threshold, execute,
                                     db_path=self.db, continuation=token)

    async def test_inventory_requires_confirmed_absence(self):
        async def vanished(href):
            del self.cal.data[href]
            raise TimeoutError()

        with patch.object(self.cal, 'get', side_effect=NotFoundError('old')):
            first = await self.fix()
        self.assertEqual(first['pending'], 1)  # still listed
        with patch.object(self.cal, 'get', vanished):
            retry = await self.fix(first['continuation'])
        self.assertEqual(retry['pending'], 1)  # timeout is not proof
        result = await self.fix(first['continuation'])
        self.assertTrue(result['complete'])
        self.assertEqual((result['errors'], result['fixed'], result['pending']), ([], 0, 0))
        self.assertFalse(self.cal.uploads or self.cal.deletes)

    async def test_fixed_now_counts_only_new_confirmations(self):
        preview = await self.fix(execute=False)
        with patch.object(fixuids, 'MAX_ITEMS', 1):
            first = await self.fix(collection=None)
        token = first['continuation']
        self.assertIsNotNone(token)
        resumed = await self.fix(collection=None)  # implicit resume
        replay = await self.fix(token, collection=None)
        results = (preview, first, resumed, replay)
        self.assertEqual([r['fixed'] for r in results], [0, 1, 2, 2])
        self.assertEqual([r.get('fixed_now') for r in results], [0, 1, 1, 0])
        for result in results:
            self.assertIs(type(result['fixed_now']), int)

    async def test_unfinished_only_overlapping_execute_jobs(self):
        import repair_journal as journal
        self.cal.data['other'] = (event('short', 'Other'), '"3"')
        with patch.object(fixuids, 'MAX_ITEMS', 1):
            await self.fix(execute=False)
            self.assertIs(journal.unfinished(self.db, 'p'), False)
            first = await self.fix()
        self.assertEqual(first['pending'], 2)  # ready + queued
        self.assertFalse(journal.blocked(self.db, 'p'))
        self.assertIs(journal.unfinished(self.db, 'p'), True)
        self.assertTrue(journal.unfinished(self.db, 'p', 'one'))
        self.assertFalse(journal.unfinished(self.db, 'p', 'two'))
        self.assertFalse(journal.unfinished(self.db, 'q'))
        await self.fix(first['continuation'])
        self.assertFalse(journal.unfinished(self.db, 'p'))

    async def test_delete_retry(self):
        self.cal.fail = "delete"
        first = await self.fix()
        self.assertEqual(first["pending"], 1)
        self.assertFalse(first["complete"])
        self.assertNotIn("sensitive", json.dumps(first))
        import repair_journal as journal
        journal.init(self.db)
        self.assertTrue(journal.blocked(self.db, None))
        self.assertFalse(journal.blocked(self.db, "p", "two"))
        self.cal.fail = None
        result = await self.fix(first["continuation"])
        self.assertEqual(len(self.cal.uploads), 1)
        self.assertEqual(self.cal.deletes, [("old", '"1"')] * 2)
        self.assertEqual(result["fixed"], 1)
        self.assertTrue(result["complete"])
        self.assertFalse(journal.blocked(self.db, "p"))
        row, = journal.history(self.db, "p")
        self.assertTrue({"collection", "status", "updated_at"} <= row.keys())
        self.assertEqual(row["fixed"], 1)
        json.dumps(row)
    async def test_crash_boundaries(self):
        import repair_journal as journal
        class Crash(BaseException):
            pass
        for stage in ("upload", "delete"):
            for after in (False, True):
                with self.subTest(stage=stage, after=after):
                    self.db = self.db.with_name(f"{stage}{after}.db")
                    cal = self.cals["one"] = Calendar()
                    operation = getattr(cal, stage)

                    async def interrupted(*args):
                        self.assertTrue(journal.blocked(self.db, "p", "one"))
                        if after:
                            await operation(*args)
                        raise Crash()

                    with patch.object(cal, stage, interrupted):
                        with self.assertRaises(Crash):
                            await self.fix()
                    journal.init(self.db)
                    result = await self.fix()
                    self.assertEqual((result["fixed"], result["complete"]), (1, True))
                    self.assertEqual(len(cal.uploads), 1)
                    self.assertEqual(len(cal.deletes), 1)
                    self.assertFalse(journal.blocked(self.db, None))
    async def test_conflicts_before_upload(self):
        import repair_journal as journal
        for i, tag in enumerate((None, '*', 'W/"weak"', '"changed"', '"1"')):
            with self.subTest(tag=tag):
                self.db = self.db.with_name(f"version{i}.db")
                cal = self.cals["one"] = Calendar()
                if i == 4:
                    cal.data["earlier-copy"] = event("other"), '"2"'
                else:
                    async def altered(href):
                        return cal.data[href][0], tag
                    cal.get = altered
                result = await self.fix()
                self.assertEqual(result["conflicts"], 1)
                self.assertTrue(journal.blocked(self.db, "p", "one"))
                self.assertFalse(cal.uploads or cal.deletes)
    async def test_blocks_preview(self):
        self.cal.data = {str(i): (event(str(i)), '"1"') for i in range(9999)}
        exact = await self.fix(execute=False, collection=None)
        self.assertEqual((exact["processed"], exact["complete"]), (10000, True))
        self.cal.data["another"] = (event("another"), '"2"')
        self.cal.reads.clear()
        first = await self.fix(execute=False, collection=None)
        self.assertEqual((first["processed"], first["complete"]), (10000, False))
        self.cal.data = dict(reversed(self.cal.data.items()))
        with self.assertRaises(ValueError):
            await self.fix(first["continuation"], collection=None)
        last = await self.fix(first["continuation"], execute=False, collection=None)
        self.assertEqual((last["processed"], last["count"], last["complete"]), (10001, 1, True))
        self.assertEqual(len(self.cal.reads), 10000)
        for cal in self.cals.values():
            self.assertFalse(cal.uploads or cal.deletes)

    async def test_blocks_execute(self):
        cal = self.cal
        cal.data = {str(i): (event(str(i)*80, str(i)), '"1"') for i in range(3)}

        async def upload(item):
            cal.uploads.append(item.uid)
            cal.data[item.uid] = (item, '"4"')
            return item.uid, '"4"'
        cal.upload = upload
        with patch.object(fixuids, "MAX_ITEMS", 2):
            first = await self.fix()
            self.assertFalse(first["complete"])
            cal.data = dict(reversed(cal.data.items()))
            second = await self.fix(first["continuation"])
            self.assertLessEqual(second["fixed"] - first["fixed"], 2)
            last = second if second["complete"] else await self.fix(second["continuation"])
            self.assertEqual((last["processed"], last["fixed"], last["complete"]), (3, 3, True))
            self.assertEqual(len(set(cal.uploads)), 3)
    async def test_unverified_after_timeout(self):
        cal = self.cal
        original_upload = cal.upload

        async def changed(item):
            await original_upload(item.with_uid("server-changed"))
            raise TimeoutError()
        cal.upload = changed
        first = await self.fix()
        self.assertIn("old", cal.data)
        retry = await self.fix(first["continuation"])
        self.assertEqual(len(cal.uploads), 1)
        self.assertFalse(cal.deletes)
        self.assertEqual((retry["conflicts"], retry["errors"]), (1, []))
        self.assertTrue(retry["notes"])

    async def test_copy_or_original_changed(self):
        for change in ("original", "content", "missing", "duplicate"):
            with self.subTest(change=change):
                self.db = self.db.with_name(change + ".db")
                cal = self.cals["one"] = Calendar()
                cal.fail = "delete"
                first = await self.fix()
                cal.fail = None
                if change == "original":
                    cal.data["old"] = (event("a" * 80), '"other"')
                elif change == "missing":
                    del cal.data["server-name"]
                elif change == "duplicate":
                    cal.data["other"] = cal.data["server-name"]
                else:
                    cal.data["server-name"] = (event(cal.uploads[0], "Altered"), '"2"')
                retry = await self.fix(first["continuation"])
                self.assertEqual((retry["conflicts"], retry["errors"]), (1, []))
                self.assertEqual(len(cal.deletes), 1)
                self.assertEqual(len(cal.uploads), 1)
                self.assertIn("old", cal.data)

    async def test_manual_resolution_rechecks_without_writes(self):
        import repair_journal as journal
        self.cal.fail = 'delete'
        await self.fix()
        original = self.cal.data['old'][0]
        self.cal.data['old'] = (original, '"3"')
        self.assertEqual((await self.fix())['conflicts'], 1)
        self.assertTrue(journal.blocked(self.db, 'p'))
        self.assertEqual((await self.fix())['conflicts'], 1)
        del self.cal.data['old']  # user verified the replacement and removed the original
        self.assertEqual((await self.fix(execute=False))['pending'], 1)
        self.assertTrue((await self.fix())['complete'])
        self.assertFalse(journal.blocked(self.db, 'p'))
        self.assertEqual((len(self.cal.uploads), len(self.cal.deletes)), (1, 1))

    async def test_lost_delete_confirmation_visible_in_preview(self):
        import repair_journal as journal
        delete = self.cal.delete

        async def lost(*args):
            await delete(*args)
            raise TimeoutError()
        self.cal.delete = lost
        first = await self.fix()
        self.assertEqual(first["pending"], 1)
        preview = await self.fix(execute=False)
        self.assertTrue(preview["complete"])
        self.assertEqual((preview["count"], preview["pending"]), (0, 1))
        self.assertTrue(journal.blocked(self.db, "p"))
        result = await self.fix()
        self.assertEqual(result["fixed"], 1)
        self.assertFalse(journal.blocked(self.db, "p"))
        self.assertEqual(len(self.cal.deletes), 1)
        self.assertEqual((await self.fix(first["continuation"]))["fixed"], 1)

    async def test_failed_upload_reuses_same_uid(self):
        cal = self.cal
        attempted = []

        async def fail(item):
            attempted.append(item.uid)
            raise TimeoutError()
        with patch.object(cal, "upload", fail):
            first = await self.fix()
        self.assertFalse(cal.deletes)
        self.assertIn("old", cal.data)
        self.assertEqual(len(first["errors"]), 1)
        with self.assertRaises(ValueError):
            await self.fix(first["continuation"], threshold=51)
        result = await self.fix(first["continuation"])
        self.assertEqual(result["fixed"], 1)
        self.assertEqual(cal.uploads, attempted)
    async def test_binding_ignores_policy_but_checks_both_ids(self):
        mapping = self.store.get()['pairs']['p']['collections'][0]
        mapping.extend(['a_to_b', 'a wins'])
        self.cal.fail = 'delete'
        first = await self.fix()
        self.cal.fail = None
        mapping[3:] = ['b_to_a', 'b wins']
        for index in (1, 2):
            mapping[index] = 'changed'
            with self.assertRaisesRegex(ValueError, 'target changed'):
                await self.fix(first['continuation'])
            mapping[index] = 'one'
        self.assertTrue((await self.fix(first['continuation']))['complete'])

    async def test_legacy_binding_upgrades_on_verified_resume(self):
        from contextlib import closing
        import repair_journal as journal
        mapping = self.store.get()['pairs']['p']['collections'][0]
        mapping.extend(['a_to_b', 'a wins'])
        legacy = fixuids.digest(json.dumps(['A', 'B', 'calendar', mapping]))
        self.cal.fail = 'delete'
        token = (await self.fix())['continuation']
        with closing(journal.connect(self.db)) as db, db:
            db.execute("UPDATE repair_jobs SET binding=? || substr(binding, instr(binding, ':')) WHERE token=?",
                       (legacy, token))
        self.assertEqual((await self.fix(token))['pending'], 1)
        mapping[3:] = ['b_to_a', 'b wins']
        self.cal.fail = None
        self.assertTrue((await self.fix(token))['complete'])
        self.assertEqual(len(self.cal.uploads), 1)

    async def test_stale_discovery_blocks_entire_repair_before_upload(self):
        self.store.get()['pairs']['p']['collections'][1][1] = 'new'
        with self.assertRaisesRegex(ValueError, 'reload collections'):
            await self.fix(collection=None)
        self.assertFalse(self.cal.uploads or self.cal.deletes)

    async def test_linked_repair_blocks_other_mapping_until_resume(self):
        from db import Database
        from runner import Runner
        cfg = self.store.get()
        cfg['pairs']['p']['collections'].append(['alias','one','other'])
        cfg['pairs']['copy'] = dict(a='A', b='B', collections=[['backup','one','backup']])
        runner = Runner(Database(str(self.db)), self.store)
        self.addCleanup(runner.db._conn.close)
        self.cal.fail = 'delete'
        token = (await self.fix())['continuation']
        self.assertEqual(runner.write_hold('copy', 'backup'), 'unfinished UID repair')
        self.assertEqual(runner.write_hold('p', 'alias'), 'unfinished UID repair')
        self.assertIsNone(runner.linked_hold('p', 'one'))
        with self.assertRaisesRegex(ValueError, 'repair'):
            await runner.clear('copy','a',0,True,token='other',confirmed=True)
        with self.assertRaisesRegex(ValueError, 'repair'):
            await runner.fix_uids('copy','a','backup',50,True)
        self.cal.fail = None
        done = await runner.fix_uids('p','a','one',50,True,token)
        self.assertTrue(done['complete'])
        self.assertIsNone(runner.write_hold('copy', 'backup'))

    async def test_unresolved_mapping_can_be_loaded(self):
        with patch("enrich._collection_deltas", return_value={"two": ({}, {})}):
            unresolved = await self.fix()
        self.assertFalse(unresolved["complete"])
        self.assertFalse(self.cal.uploads)
        resumed = await self.fix(unresolved["continuation"])
        self.assertEqual(resumed["fixed"], 1)
