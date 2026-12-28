import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch
import test_stop


class RepairIntegration(unittest.IsolatedAsyncioTestCase):
    setUp = test_stop.StopTests.setUp

    async def test_unfinished_block_is_not_success(self):
        import runner
        result = dict(errors=[], account='test', threshold=50, fixed=1, processed=10000,
                      count=1, complete=False, conflicts=0, pending=0, continuation='more')
        req = Mock(json=AsyncMock(return_value=dict(pair='p', side='a', continuation='cursor')))
        with patch.object(runner.fixuids, 'run_fix', AsyncMock(return_value=result)) as fix:
            out = await self.main._do_fix(req, True)
        self.assertEqual(self.r.db.get_run(out['run_id'])['status'], 'incomplete')
        self.assertEqual(fix.call_args.kwargs['continuation'], 'cursor')
        self.assertEqual(fix.call_args.kwargs['db_path'], self.r.db.path)

    async def test_guard_all_writers(self):
        import runner
        self.r._exec = AsyncMock(return_value=(0, []))
        with patch.object(runner, 'repair_journal', create=True) as journal:
            journal.blocked.side_effect = lambda path, pair, short: short in ('one', None)
            result = await self.r.run_sync('p', 'one', 'manual')
            self.assertEqual(result['status'], 'skipped')
            self.assertTrue(result['warnings'])
            await self.r.run_sync_all()
            self.r._exec.assert_awaited_once()
            self.assertEqual(self.r._exec.call_args.args[0][-1], 'p__two')
            self.assertEqual((await self.r.diagnose('p','one'))['status'], 'failed')
            with self.assertRaisesRegex(ValueError, 'repair'):
                await self.r.clear('p','a',0,True)
            self.assertFalse(self.r.busy)

    async def test_repair_api_resume_after_restart(self):
        from test_fixuids import Calendar
        cal = Calendar()
        req = Mock(json=AsyncMock(return_value=dict(pair='p', side='a', collection='one')))
        with patch('enrich._collection_deltas', return_value={'one': ({'url':'one'}, {})}), \
             patch('vdirsyncer.cli.utils.storage_instance_from_config', AsyncMock(return_value=cal)):
            preview = await self.main._do_fix(req, False)
            self.assertTrue(preview['complete'])
            self.assertFalse(cal.uploads)
            cal.fail = 'delete'
            first = await self.main._do_fix(req, True)
            self.assertFalse(first['complete'])
            self.main.runner = self.main.Runner(self.r.db, self.r.store)
            self.assertEqual((await self.main.runner.run_sync('p','one'))['status'], 'skipped')
            cal.fail = None
            final = await self.main._do_fix(req, True)
            self.assertTrue(final['complete'])
            self.assertEqual(len(cal.uploads), 1)
            self.assertEqual(self.r.db.get_run(final['run_id'])['status'], 'success')
            rows = self.main.api_repair_history('p','local')
            self.assertEqual([r['status'] for r in rows if r['execute']], ['complete'])

    async def test_cancel_repair(self):
        import runner
        ready = asyncio.Event()
        async def hold(*args, **kwargs):
            ready.set()
            await asyncio.Event().wait()
        with patch.object(runner.fixuids, 'run_fix', hold):
            task = asyncio.create_task(self.r.fix_uids('p','a','one',50,True))
            await asyncio.wait_for(ready.wait(), 3)
            self.assertTrue(self.r.cancel())
            await asyncio.gather(task, return_exceptions=True)
            self.assertEqual(self.r.db.get_run(1)['status'], 'cancelled')
            self.assertFalse(self.r.busy)

    async def test_restart_closes_interrupted_repair(self):
        db = self.r.db
        rid = db.start_run('repair', 'p','manual','2026-01-01')
        self.main.Runner(db, self.r.store)
        self.assertEqual(db.get_run(rid)['status'], 'incomplete')
        self.assertTrue(db.get_run(rid)['finished_at'])
        self.assertEqual(self.main.api_repair_history('p','local'), [])
