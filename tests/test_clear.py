import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from vdirsyncer.exceptions import NotFoundError
import clear
from store import vpair_name


class Storage:
    def __init__(self):
        self.items = {'one': '"1"'}
        self.calls = []
        self.unreadable = set()

    async def list(self):
        for entry in self.items.items():
            yield entry

    async def get(self, href):
        if href in self.unreadable:
            raise TimeoutError('secret')
        if href not in self.items:
            raise NotFoundError()
        return SimpleNamespace(raw=href), self.items[href]

    async def delete(self, href, tag):
        self.calls.append(href)
        assert self.items[href] == tag
        del self.items[href]


class Clear(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / 'journal.db'
        self.status = Path(tmp.name) / vpair_name('p', 'x') / 'x.items'
        self.status.parent.mkdir()
        self.status.touch()
        self.pair = dict(a='A', b='B', collections=[['x','1','2']], labels={'x':'Work'})
        self.cfg = dict(pairs={'p':self.pair}, accounts={'A':{'name':'Home'}, 'B':{}})
        self.store = SimpleNamespace(get=lambda: self.cfg)
        self.x = Storage()
        self.y = Storage()
        self.deltas = {k: ({'url': k, 'collection': a}, {'url': k, 'collection': b})
                       for k, a, b in [('x','1','2'), ('y','3','4')]}

        async def open_storage(conf, **kwargs):
            return {'x': self.x, 'y': self.y}[conf['url']]

        for target, value in [('enrich.STATUS_PATH', tmp.name),
                              ('enrich._collection_deltas', lambda p: self.deltas),
                              ('vdirsyncer.cli.utils.storage_instance_from_config', open_storage)]:
            mock = patch(target, value)
            mock.start()
            self.addCleanup(mock.stop)

    async def test_stale_discovery_cannot_authorize_clear(self):
        self.pair['service'] = 'contacts'
        self.deltas['x'][0]['collection'] = 'old'
        with self.assertRaisesRegex(ValueError, 'reload collections'):
            await self.call()
        self.assertFalse(self.x.calls)

    async def test_linked_clear_blocks_backup_until_owner_resumes(self):
        from db import Database
        from runner import Runner
        self.pair['service'] = 'contacts'
        self.cfg['accounts']['R'] = {}
        self.cfg['pairs']['copy'] = dict(a='R', b='A', service='contacts', direction='b_to_a',
                                         collections=[['mirror','r','1'], ['other','r2','9']])
        runner = Runner(Database(str(self.db)), self.store)
        self.addCleanup(runner.db._conn.close)
        token = (await self.call())['token']
        with patch.object(self.x, 'delete', side_effect=TimeoutError):
            self.assertEqual((await self.execute(token))['stage'], 'deleting')
        self.assertEqual(runner.write_hold('copy', 'mirror'), 'unfinished Clear')
        self.assertIsNone(runner.write_hold('copy', 'other'))
        self.assertIsNone(runner.linked_hold('p', 'x'))
        self.assertEqual((await runner.run_sync('copy','mirror'))['status'], 'skipped')
        self.assertEqual((await runner.diagnose('copy','mirror'))['status'], 'failed')
        with self.assertRaisesRegex(ValueError, 'Clear'):
            await runner.fix_uids('copy','b',None,50,True)
        with self.assertRaisesRegex(ValueError, 'Clear'):
            await runner.clear('copy','b',0,True,'mirror',token='other',confirmed=True)
        done = await runner.clear('p','a',0,True,token=token,confirmed=True,names={'x':'Work'})
        self.assertEqual(done['stage'], 'done')
        self.assertIsNone(runner.write_hold('copy', 'mirror'))

    def test_reset_requires_verified_removal(self):
        with patch('os.remove', lambda path: None), self.assertRaises(OSError):
            clear._reset_sync_status('p', 'x')
        with patch('os.remove', side_effect=PermissionError), self.assertRaises(PermissionError):
            clear._reset_sync_status('p', 'x')
    async def call(self, execute=False, token=None, months=0, **kwargs):
        return await clear.run_clear(self.store, 'p', 'a', months, execute,
                                     db_path=self.db, token=token, **kwargs)

    async def test_complete_preview_and_exact_names(self):
        self.pair['collections'].append(['y','3','4'])
        result = await self.call()
        self.assertEqual((result['stage'], result['count']), ('ready',2))
        token = result['token']
        names = {'x':'Work','y':'y'}
        for key, flag, labels in [(None,True,names), (token,1,names), (token,True,{'x':'Work'}),
                                  (token,True,dict(names,x='work'))]:
            with self.assertRaises(ValueError):
                await self.call(True,key,confirmed=flag,names=labels)
        self.assertFalse(self.x.calls or self.y.calls)
        self.assertTrue(self.status.exists())
        done = await self.call(True,token,confirmed=True,names=names)
        self.assertEqual((done['stage'],done['deleted_now']),('done',2))
        self.assertFalse(self.status.exists())
        self.assertTrue(all(r['reset'] for r in done['rows']))
    def execute(self, token):
        return self.call(True, token, confirmed=True, names={'x':'Work'})

    async def test_lost_response_restart(self):
        import clear_journal as journal
        original = self.x.delete
        locks = []

        async def lost(href, tag):
            locks.extend(journal.holds(self.db))
            await original(href, tag)
            raise TimeoutError('secret')

        self.x.delete = lost
        ready = await self.call()
        self.assertEqual(ready['ttl_seconds'], 1800)
        token = ready['token']
        partial = await self.execute(token)
        self.assertEqual(locks, [('p','x')])
        self.assertEqual(partial['stage'], 'deleting')
        self.assertNotIn('secret', str(partial))
        self.assertTrue(self.status.exists())
        journal.init(self.db)
        self.assertEqual(journal.active(self.db,'p')[0]['token'], token)
        self.assertTrue(journal.blocked(self.db,'p'))
        self.assertFalse(journal.blocked(self.db,'p','y'))
        with patch('clear_journal.time.time',return_value=ready['expires_at']+1):
            done = await self.execute(token)
        self.assertEqual((done['stage'],done['deleted']),('done',1))
        self.assertEqual(self.x.calls,['one'])
        self.assertFalse(journal.holds(self.db))
        self.assertFalse(journal.active(self.db,'p'))
    async def test_unresolved_delete_is_not_a_skip(self):
        token = (await self.call())['token']
        async def unknown(href, tag):
            self.x.items[href] = '\"2\"'
            raise TimeoutError
        self.x.delete = unknown
        await self.execute(token)
        result = await self.execute(token)
        self.assertTrue(result['rows'][0]['blocked'])
        self.assertTrue(self.status.exists())
        self.x.items.clear()
        self.assertEqual((await self.execute(token))['stage'], 'done')
    async def test_filtered_preview(self):
        import sys
        from datetime import date
        self.cfg['display_timezone'] = 'Asia/Tokyo'
        self.x.items = {k:'"1"' for k in ('selected','outside','invalid','protected')}
        def classify(raw, cutoff, zone):
            self.assertIsInstance(cutoff,date)
            self.assertEqual(zone,'Asia/Tokyo')
            return raw
        with patch.dict(sys.modules,calendar_data=SimpleNamespace(classify=classify)):
            preview = await self.call(months=2)
        row = preview['rows'][0]
        self.assertEqual([row[k] for k in self.x.items],[1,1,1,1])
        self.assertIsNotNone(preview['cutoff'])
        await self.call(True,preview['token'],months=2,confirmed=True)
        self.assertEqual(self.x.calls,['selected'])
        self.pair['service'] = 'contacts'
        with self.assertRaises(ValueError):
            await self.call(months=1)
    async def test_only_reset_after_partial_failure(self):
        self.x.items['two'] = '"2"'
        original = self.x.delete
        async def fail_second(href, tag):
            if href == 'two':
                raise TimeoutError
            await original(href,tag)
        self.x.delete = fail_second
        token = (await self.call())['token']
        one = await self.execute(token)
        self.assertEqual((one['deleted'],one['rows'][0]['failed']),(1,1))
        self.assertTrue(self.status.exists())
        self.x.delete = original
        with patch('os.remove',side_effect=PermissionError):
            two = await self.execute(token)
        self.assertEqual((two['deleted'],two['deleted_now']),(2,1))
        self.assertTrue(two['rows'][0]['blocked'])
        self.assertTrue(two['errors'])
        with patch('vdirsyncer.cli.utils.storage_instance_from_config',side_effect=TimeoutError):
            done = await self.execute(token)
        self.assertEqual((done['stage'],done['deleted_now']),('done',0))
        self.assertFalse(done['errors'])
        self.assertFalse(self.status.exists())
        self.assertEqual(self.x.calls,['one','two'])
    async def test_precondition_failure_not_deleted(self):
        from vdirsyncer.exceptions import PreconditionFailed
        async def changed(href, tag):
            raise PreconditionFailed()
        self.x.delete = changed
        result = await self.execute((await self.call())['token'])
        self.assertEqual((result['stage'], result['rows'][0]['changed']), ('done',1))
        self.assertTrue(self.status.exists())
    async def test_midnight_resume_preserves_cutoff(self):
        import sys
        from datetime import datetime
        clock = SimpleNamespace(now=lambda zone: datetime(2026,1,1))
        with patch('clear.datetime',clock), patch.dict(sys.modules,calendar_data=SimpleNamespace(
                classify=lambda *args: 'selected')):
            ready = await self.call(months=1)
            self.assertEqual(ready['cutoff'],'2025-12-02')
            clock.now = lambda zone: datetime(2026,1,2)
            with self.assertRaises(ValueError):
                await self.call(True,ready['token'],months=1,confirmed=True)
            clock.now = lambda zone: datetime(2026,1,1)
            with patch('os.remove',side_effect=PermissionError):
                await self.call(True,ready['token'],months=1,confirmed=True)
            clock.now = lambda zone: datetime(2026,1,2)
            self.cfg['display_timezone'] = 'Asia/Tokyo'
            self.assertNotEqual(ready['timezone'], self.cfg['display_timezone'])
            with self.assertRaises(ValueError):
                await self.call(True,ready['token'],months=2,confirmed=True)
            done = await self.call(True,ready['token'],months=1,confirmed=True)
            self.assertEqual(done['timezone'],ready['timezone'])
            self.assertEqual(done['cutoff'],ready['cutoff'])
            self.assertEqual(done['stage'],'done')
    async def test_no_overlapping_executions(self):
        first = await self.call()
        other = await self.call()
        self.x.unreadable.add('one')
        await self.execute(first['token'])
        self.x.unreadable.clear()
        with self.assertRaises(ValueError):
            await self.execute(other['token'])
        self.assertFalse(self.x.calls)
        self.assertEqual((await self.execute(first['token']))['stage'],'done')
    async def test_cancelled_preview_resumes_after_completed_reads(self):
        import asyncio
        import clear_journal as journal
        self.x.items['two'] = '"2"'
        reads = []
        original = self.x.get
        async def get(href):
            reads.append(href)
            if len(reads) == 2:
                raise asyncio.CancelledError
            return await original(href)
        self.x.get = get
        with self.assertRaises(asyncio.CancelledError):
            await self.call()
        token = journal.active(self.db,'p')[0]['token']
        result = await self.call(token=token)
        self.assertEqual(result['stage'],'ready')
        self.assertEqual(reads,['one','two','two'])
    async def test_real_block_limits_across_collections(self):
        import asyncio
        asyncio.get_running_loop().slow_callback_duration = 30
        self.x.items = {str(n):'"1"' for n in range(10000)}
        exact = await self.call(collection='x')
        self.assertEqual((exact['stage'],exact['processed']),('ready',10000))
        self.pair['collections'].append(['y','3','4'])
        first = await self.call()
        token = first['token']
        names = {'x':'Work','y':'y'}
        self.assertEqual((first['stage'],first['processed'],first['total']),('preview',10000,10001))
        with self.assertRaises(ValueError):
            await self.call(True,token,confirmed=True,names=names)
        self.x.items = dict(reversed(self.x.items.items()))
        self.y.items['later'] = '"3"'
        self.assertEqual((await self.call(token=token))['count'],10001)
        result = await self.call(True,token,confirmed=True,names=names)
        self.assertEqual((result['stage'],result['deleted']),('deleting',10000))
        done = await self.call(True,token,confirmed=True,names=names)
        self.assertEqual((done['stage'],done['deleted_now'],done['deleted']),('done',1,10001))
        self.assertEqual(self.y.items,{'later':'"3"'})
    async def test_confirmation_expiry_and_target_binding(self):
        ready = await self.call()
        token = ready['token']
        with patch('clear_journal.time.time',return_value=ready['expires_at']), self.assertRaises(ValueError):
            await self.execute(token)
        for target, override in [(self.cfg,dict(display_timezone='UTC')),
                                 (self.cfg['accounts']['B'],dict(username='other')),
                                 (self.deltas['x'][0],dict(url='y'))]:
            with patch.dict(target,override), self.assertRaises(ValueError):
                await self.execute(token)
        with patch.dict(self.pair['labels'],x='New'), self.assertRaises(ValueError):
            await self.call(True,token,confirmed=True,names={'x':'New'})
        self.assertFalse(self.x.calls or self.y.calls)

    async def test_changed_only_empty_and_unreadable(self):
        self.x.unreadable.add('one')
        result = await self.call()
        self.assertEqual((result['stage'],result['rows'][0]['unreadable']),('preview',1))
        with self.assertRaises(ValueError):
            await self.execute(result['token'])
        self.x.unreadable.clear()
        ready = await self.call(token=result['token'])
        self.x.items.update(one='"2"',new='"3"')
        done = await self.execute(ready['token'])
        self.assertEqual((done['stage'],done['rows'][0]['changed']),('done',1))
        self.x.items.clear()
        empty = await self.execute((await self.call())['token'])
        self.assertEqual((empty['stage'],empty['count']),('done',0))
        self.assertTrue(self.status.exists())
        self.assertFalse(self.x.calls)

    async def test_weak_version_cannot_authorize_delete(self):
        self.x.items['one'] = 'W/"weak"'
        result = await self.call()
        self.assertEqual(result['stage'],'preview')
        with self.assertRaises(ValueError):
            await self.execute(result['token'])

    async def test_password_change_does_not_strand_guard(self):
        token = (await self.call())['token']
        self.x.unreadable.add('one')
        await self.execute(token)
        self.cfg['accounts']['A']['password'] = 'rotated'
        self.x.unreadable.clear()
        self.assertEqual((await self.execute(token))['stage'],'done')
    async def test_missing_google_token_never_opens_storage(self):
        self.cfg['accounts']['A']['kind'] = 'google'
        with patch('enrich.TOKEN_DIR', str(self.db.parent)), self.assertRaises(ValueError):
            await self.call()

    async def test_missing_href_does_not_authorize_delete(self):
        self.x.items = {'': '"1"'}
        result = await self.call()
        self.assertEqual(result['stage'],'preview')
        self.assertTrue(result['errors'])

    def test_reset_refuses_unsafe_status_name(self):
        with self.assertRaises(ValueError):
            clear._reset_sync_status('p','../other')
