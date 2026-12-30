import unittest
from unittest.mock import patch, Mock
from test_dup_core import card
import test_dup_core


class ArchiveSafety(unittest.IsolatedAsyncioTestCase):
    setUp = test_dup_core.TestService.setUp
    restart = test_dup_core.TestService.restart
    scan = test_dup_core.TestService.scan
    request = test_dup_core.TestService.request
    preview = test_dup_core.TestService.preview

    async def test_progress_does_not_count_an_unacknowledged_delete(self):
        self.a.insert(card('2'))
        token = (await self.preview())['token']
        seen = []
        original = self.a.delete

        async def capture(href, etag):
            seen.extend(self.s.progress())
            await original(href, etag)

        self.a.delete = capture
        await self.request('apply', token=token)
        self.assertEqual(seen, [{'done': 2, 'total': 3, 'kind': 'apply', 'status': 'running'}])
        self.assertEqual(self.s.progress(), [])

    async def test_rotate_password_during_interruption(self):
        self.a.insert(card('2'))
        token = (await self.preview())['token']
        async def offline(*args):
            raise TimeoutError()
        with patch.object(self.a, 'delete', offline), self.assertRaises(ValueError):
            await self.request('apply', token=token)
        self.cfg['accounts']['i']['password'] = str(id(self))
        self.restart()
        await self.request('resume', token=token)
        self.assertEqual(len(self.a), 1)

    async def test_exact_legacy_binding_for_resume_and_restore(self):
        import json
        from contact_guard import digest
        from dup_core import resolve

        self.a.insert(card('2'))
        token = (await self.preview())['token']
        payload = json.loads(self.s.job(token)['payload'])
        current = payload['binding']
        payload['binding'] = digest(resolve(self.cfg, 'p', 'c'), [('p', 'c')])
        with self.s.db() as db:
            db.execute('UPDATE jobs SET payload=? WHERE token=?', (json.dumps(payload), token))
        with patch.object(self.a, 'delete', side_effect=TimeoutError), self.assertRaises(ValueError):
            await self.request('apply', token=token)
        self.restart()
        self.assertTrue(self.s.holds())
        self.cfg['accounts']['i']['password'] = 'changed'
        with self.assertRaisesRegex(ValueError, 'Mapping changed'):
            await self.request('resume', token=token)
        del self.cfg['accounts']['i']['password']
        await self.request('resume', token=token)
        self.cfg['accounts']['i']['username'] = 'other'
        with self.assertRaisesRegex(ValueError, '[Mm]apping changed'):
            await self.request('restore_preview', token=token, ids=[])
        del self.cfg['accounts']['i']['username']
        restore = await self.request('restore_preview', token=token, ids=[])
        await self.request('restore', token=restore['token'])
        self.assertEqual(len(self.a), 2)
        self.assertTrue(current.startswith('v2:'))

    async def test_independent_google_reconnects_with_missing_tokens(self):
        import json
        from vdirsyncer.sync.status import SqliteStatus

        self.cfg['accounts'].update(j={'kind':'icloud'}, h={'kind':'google'})
        self.cfg['pairs']['q'] = dict(self.cfg['pairs']['p'], a='j', b='h')
        other = self.status / 'q__c/c.items'
        other.parent.mkdir()
        SqliteStatus(str(other)).close()
        (self.root / 'acc_h_card.token').touch()
        cache = json.loads((self.status / 'p.collections').read_text())
        self.a.insert(card('2'))
        tokens = {}
        for pair, account in [('p','g'), ('q','h')]:
            self.scope['pair'] = pair
            cache['collections'][0][1][1]['url'] = (
                f'https://www.googleapis.com/carddav/v1/principals/{account}/lists/b/')
            (self.status / f'{pair}.collections').write_text(json.dumps(cache))
            tokens[account] = (await self.preview())['token']
            with patch.object(self.a, 'delete', side_effect=TimeoutError), self.assertRaises(ValueError):
                await self.request('apply', token=tokens[account])
        self.restart()
        self.assertEqual(len(self.s.holds()), 2)
        for missing in ('g', 'h'):
            (self.root / f'acc_{missing}_card.token').unlink()
            for account in ('g', 'h'):
                with self.subTest(missing=missing, account=account):
                    bindings = self.s.google_bindings(self.cfg, account)
                    self.assertEqual(set(bindings), {tokens[account]})
                    self.assertTrue(bindings[tokens[account]][-1].endswith(f'/{account}/lists/b'))

    async def test_no_headroom_stops_before_writes(self):
        self.a.insert(card('2'))
        plan = await self.preview()
        original = dict(self.a), dict(self.b)
        with patch('shutil.disk_usage', return_value=Mock(free=1)):
            with self.assertRaisesRegex(ValueError, 'space'):
                await self.request('apply', token=plan['token'])
        self.assertEqual(original, (self.a, self.b))
        self.assertFalse(self.s.holds())
