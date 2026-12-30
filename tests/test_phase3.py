import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

import test_stop


def request(**body):
    return Mock(json=AsyncMock(return_value=body))


class ClearIntegration(unittest.IsolatedAsyncioTestCase):
    setUp = test_stop.StopTests.setUp

    async def test_zone_config(self):
        self.assertEqual(self.r.store.public_view()['display_timezone'], 'Europe/Berlin')
        self.assertIn('America/Toronto', self.main.api_timezones('local'))
        for invalid in [True, '', 'not-a-zone', None]:
            with self.assertRaises(self.main.HTTPException):
                await self.main.api_save_config(request(display_timezone=invalid), 'local')
        await self.main.api_save_config(request(display_timezone='America/Toronto'), 'local')
        self.assertEqual(self.r.store.get()['display_timezone'], 'America/Toronto')

    async def test_api_requires_token_and_real_confirmation(self):
        with patch.object(self.r, 'clear', AsyncMock()) as clear:
            for params in [{}, {'token':'x'}, {'confirmed': True},
                           {'token':'x', 'confirmed':'false'}, {'months':-2},
                           {'months':True}, {'months':'0'}, {'collection':'unknown'}]:
                with self.subTest(params=params), self.assertRaises(self.main.HTTPException):
                    await self.main._do_clear(request(pair='p',side='a',**params), True)
            clear.assert_not_awaited()

    async def test_hold_visible_and_cannot_remove_pair(self):
        with patch.object(self.main, 'clear_journal', create=True) as journal:
            journal.holds.return_value = [('p','one')]
            journal.blocked.return_value = True
            self.assertEqual(self.main._status_payload()['clear_blocks'], ['p · one'])
            with self.assertRaises(self.main.HTTPException):
                await self.main.api_del_pair('p','local')
            with self.assertRaises(self.main.HTTPException):
                await self.main.api_save_pair(request(id='p',a='a',b='b',collections=[]),'local')
            self.assertIn('p', self.r.store.get()['pairs'])

    async def test_block_guard(self):
        import runner
        self.r._exec = AsyncMock(return_value=(0, []))
        with patch.object(runner, 'clear_journal', create=True) as journal:
            journal.blocked.side_effect = lambda path, pair, short=None: short in ('one', None)
            self.assertEqual((await self.r.run_sync('p','one','manual'))['status'], 'skipped')
            await self.r.run_sync_all()
            self.r._exec.assert_awaited_once()
            self.assertEqual(self.r._exec.call_args.args[0][-1], 'p__two')
            self.assertEqual((await self.r.diagnose('p','one'))['status'], 'failed')
            with self.assertRaisesRegex(ValueError, 'Clear'):
                await self.r.fix_uids('p','a',None,50,True)
            self.assertFalse(self.r.busy)

    async def test_per_block_run_history(self):
        import runner
        result = dict(stage='deleting', errors=[], deleted_now=2, deleted=12, count=20,
                      rows=[dict(collection='one', blocked=True)],account='local',collection='one')
        with patch.object(runner.clear_mod, 'run_clear', AsyncMock(return_value=result)) as worker:
            out = await self.main._do_clear(request(pair='p',side='a',months=0,collection='one',
                token='token1',confirmed=True,names={'one':'Work'}), True)
            row = self.r.db.get_run(out['run_id'])
            self.assertEqual((row['collection'],row['status'],row['n_delete']), ('one','incomplete',2))
            self.assertEqual(worker.call_args.kwargs['names'], {'one':'Work'})
            self.assertEqual(worker.call_args.kwargs['token'], 'token1')
            self.assertNotIn('token1', row['log'])

    async def test_date_window_through_api_and_journal(self):
        import enrich
        import tempfile
        from test_fixuids import Calendar, event
        from vdirsyncer.storage.dav import Item
        from pathlib import Path
        calendar = Calendar()
        raw = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n"
               "BEGIN:VTIMEZONE\r\nTZID:Test/Example\r\nBEGIN:STANDARD\r\n"
               "DTSTART:19700101T010000\r\nTZOFFSETFROM:+0000\r\nTZOFFSETTO:+0100\r\n"
               "END:STANDARD\r\nEND:VTIMEZONE\r\nBEGIN:VEVENT\r\nUID:future\r\n"
               "DTSTART:20990615T120000Z\r\nSUMMARY:Meeting\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
        calendar.data = {'future': (Item(raw), '"one"'),
                         'past': (Item(raw.replace('2099','2000').replace('future','past')), '"two"')}
        payload = dict(pair='p', side='a', collection='one', months=1)
        deltas = {'one': ({'url':'one', 'collection':'a'}, {'url':'other', 'collection':'b'})}
        with tempfile.TemporaryDirectory() as status, patch.object(enrich,'STATUS_PATH', status), \
             patch.object(enrich, '_collection_deltas', return_value=deltas), \
             patch('vdirsyncer.cli.utils.storage_instance_from_config', AsyncMock(return_value=calendar)):
            state = Path(status) / 'p__one' / 'one.items'
            state.parent.mkdir()
            state.touch()
            preview = await self.main.api_clear_preview(request(**payload), 'local')
            self.assertEqual(preview['stage'], 'ready')
            self.assertEqual(preview['count'], 1)
            self.assertTrue(state.exists())
            self.assertFalse(calendar.deletes)
            calendar.data['new'] = (event('new'), '"three"')
            body = dict(**payload,token=preview['token'],confirmed=True)
            result = await self.main.api_clear(request(**body), 'local')
            self.assertEqual(result['stage'], 'done')
            self.assertEqual(calendar.deletes, [('future','"one"')])
            self.assertEqual(set(calendar.data), {'past','new'})
            self.assertFalse(state.exists())
            self.assertFalse(self.main._status_payload()['clear_blocks'])

    async def test_cancel_clear(self):
        import runner
        ready = asyncio.Event()
        async def hold(*args, **kwargs):
            ready.set()
            await asyncio.Event().wait()
        with patch.object(runner.clear_mod,'run_clear',hold):
            t = asyncio.create_task(self.r.clear('p','a',1,True,'one',token='test',confirmed=True))
            await asyncio.wait_for(ready.wait(), 3)
            self.assertTrue(self.r.cancel())
            await asyncio.gather(t,return_exceptions=True)
            self.assertFalse(self.r.busy)
            self.assertEqual(self.r.db.get_run(1)['status'],'cancelled')

    async def test_startup_closes_clear_run(self):
        rid = self.r.db.start_run('clear','p','manual','2026-01-01')
        self.main.Runner(self.r.db,self.r.store)
        self.assertEqual(self.r.db.get_run(rid)['status'],'incomplete')