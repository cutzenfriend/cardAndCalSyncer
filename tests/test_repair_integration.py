import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch
import test_stop


class RepairIntegration(unittest.IsolatedAsyncioTestCase):
    setUp = test_stop.StopTests.setUp

    async def test_unfinished_block_is_not_success(self):
        import runner
        result = dict(errors=[], account='test', threshold=50, fixed=8, fixed_now=1, processed=10000,
                      count=1, complete=False, conflicts=0, pending=0, continuation='more')
        req = Mock(json=AsyncMock(return_value=dict(pair='p', side='a', continuation='cursor')))
        with patch.object(runner.fixuids, 'run_fix', AsyncMock(return_value=result)) as fix:
            out = await self.main._do_fix(req, True)
        row = self.r.db.get_run(out['run_id'])
        self.assertEqual(row['status'], 'incomplete')
        self.assertEqual(row['n_update'], 1)
        self.assertIn('Rewrote 1 over-long', row['log'])
        self.assertEqual(fix.call_args.kwargs['continuation'], 'cursor')
        self.assertEqual(fix.call_args.kwargs['db_path'], self.r.db.path)

    async def test_clear_checks_even_queued_repairs_by_collection(self):
        import runner
        done = dict(stage='done', rows=[], errors=[], deleted_now=0, deleted=0, count=0)
        with patch.object(runner.repair_journal, 'unfinished', create=True,
                          side_effect=lambda path, pair, short=None: short in ('one', None)), \
             patch.object(runner.clear_mod, 'run_clear', AsyncMock(return_value=done)) as clear:
            for short in ('one', None):
                with self.subTest(short=short), self.assertRaisesRegex(ValueError, 'repair'):
                    await self.r.clear('p', 'a', 0, True, short, token='ok', confirmed=True)
            clear.assert_not_awaited()
            await self.r.clear('p', 'a', 0, True, 'two', token='ok', confirmed=True)
            clear.assert_awaited_once()

    async def test_guard_all_writers(self):
        import runner
        self.r._exec = AsyncMock(return_value=(0, []))
        with patch.object(runner, 'repair_journal', create=True) as journal:
            journal.unfinished.side_effect = lambda path, pair, short: short in ('one', None)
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
        deltas = {'one': ({'url':'one', 'collection':'a'}, {'url':'other', 'collection':'b'})}
        with patch('enrich._collection_deltas', return_value=deltas), \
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

    async def assert_conflict(self, operation):
        with self.assertRaises(self.main.HTTPException) as exc:
            await operation
        self.assertEqual(exc.exception.status_code, 409)

    async def test_legacy_repair_policy_edit_before_first_resume(self):
        import json
        from contextlib import closing
        from fixuids import digest
        from test_fixuids import Calendar

        pair = self.r.store.get()['pairs']['p']
        async def save(direction, conflict):
            body = dict(pair, id='p', register=False,
                        collections=[c[:3] + [direction, conflict] for c in pair['collections']])
            await self.main.api_save_pair(Mock(json=AsyncMock(return_value=body)), 'local')

        await save('a_to_b', 'a wins')
        old = self.r.store.get()['pairs']['p']
        mapping = next(c for c in old['collections'] if c[0] == 'one')
        legacy = digest(json.dumps([old['a'], old['b'], old['service'], mapping], sort_keys=True))
        cal = Calendar()
        cal.fail = 'delete'
        req = Mock(json=AsyncMock(return_value=dict(pair='p', side='a', collection='one')))
        deltas = {'one': ({'url':'one', 'collection':'a'}, {'url':'other', 'collection':'b'})}
        with patch('enrich._collection_deltas', return_value=deltas), \
             patch('vdirsyncer.cli.utils.storage_instance_from_config', AsyncMock(return_value=cal)):
            first = await self.main._do_fix(req, True)
            self.assertFalse(first['complete'])
            with closing(self.main.repair_journal.connect(self.r.db.path)) as db, db:
                current = db.execute('SELECT binding FROM repair_jobs').fetchone()[0]
                self.assertNotEqual(current.partition(':')[0], legacy)
                db.execute('UPDATE repair_jobs SET binding=?', (legacy + ':' + current.partition(':')[2],))
            await save('b_to_a', 'b wins')
            cal.fail = None
            deltas['one'][0]['url'] = 'other'
            with self.assertRaisesRegex(ValueError, 'Repair target changed'):
                await self.r.fix_uids('p', 'a', 'one', 0, True)
            deltas['one'][0]['url'] = 'one'
            final = await self.main._do_fix(req, True)
            self.assertTrue(final['complete'])
            self.assertEqual(len(cal.uploads), 1)

    async def test_open_repair_pins_targets_not_labels_or_policy(self):
        pair = self.r.store.get()['pairs']['p']
        body = dict(pair, id='p', name='New', labels={'one': 'Work'}, register=False,
                    collections=[c[:3] + ['b_to_a', 'b wins'] for c in pair['collections']])
        with patch.object(self.main.repair_journal, 'unfinished', create=True, return_value=True):
            await self.main.api_save_pair(Mock(json=AsyncMock(return_value=body)), 'local')
            for change in (dict(a=pair['b'], b=pair['a']), dict(service='contacts'),
                           dict(collections=[]), dict(collections=[['one', 'different', 'other']])):
                req = Mock(json=AsyncMock(return_value={**body, **change}))
                with self.subTest(change=change):
                    await self.assert_conflict(self.main.api_save_pair(req, 'local'))
            await self.assert_conflict(self.main.api_del_pair('p', 'local'))
            self.assertEqual(self.r.store.get()['pairs']['p']['collections'], body['collections'])

    async def test_account_binding_and_password_rotation(self):
        acc = self.r.store.get()['pairs']['p']['a']
        async def edit(**fields):
            req = Mock(json=AsyncMock(return_value=dict(id=acc, **fields)))
            return await self.main.api_save_account(req, 'local')
        for clear in (False, True):
            with patch.object(self.main.clear_journal, 'blocked', return_value=clear), \
                 patch.object(self.main.repair_journal, 'unfinished', create=True, return_value=not clear):
                await edit(password='rotated')
                self.assertEqual(self.r.store.get()['accounts'][acc]['password'], 'rotated')
                self.assertNotIn('kind', self.r.store.get()['accounts'][acc])
                for field in ['username', 'url', 'kind', 'cal_url', 'card_url', 'client_id'] + (['name'] if clear else []):
                    with self.subTest(clear=clear, field=field):
                        await self.assert_conflict(edit(**{field: 'different'}))

    async def test_cancel_repair(self):
        import runner
        ready = asyncio.Event()
        async def hold(*args, **kwargs):
            ready.set()
            await asyncio.Event().wait()
        with patch.object(runner.fixuids, 'run_fix', hold):
            task = asyncio.create_task(self.r.fix_uids('p','a','one',50,True))
            await asyncio.wait_for(ready.wait(), 3)
            try:
                await self.assert_conflict(self.main.api_del_pair('p', 'local'))
            finally:
                self.assertTrue(self.r.cancel())
                await asyncio.gather(task, return_exceptions=True)
            self.assertIsNone(self.r.busy_what)
            self.assertEqual(self.r.db.get_run(1)['status'], 'cancelled')
            self.assertFalse(self.r.busy)

    async def test_restart_closes_interrupted_repair(self):
        db = self.r.db
        rid = db.start_run('repair', 'p','manual','2026-01-01')
        self.main.Runner(db, self.r.store)
        self.assertEqual(db.get_run(rid)['status'], 'incomplete')
        self.assertTrue(db.get_run(rid)['finished_at'])
        self.assertEqual(self.main.api_repair_history('p','local'), [])
