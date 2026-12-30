import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import test_dup_core as fixtures
from test_dup_core import card
from dup_local import Local


def link(i='i', g='g'):
    return {'icloud': {'uid': i, 'href': i}, 'google': {'uid': g, 'href': g}}


class Ledger(unittest.TestCase):
    def test_scoped_bijection(self):
        import uid_links as ledger
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'mapping.json'
            self.assertEqual(ledger.read_links(path), [])
            ledger.write_links(path, [link()])
            self.assertEqual(ledger.read_links(path), [link()])
            for extra in [link('j','g'), link('g','k'), link('i','h'), link('','h')]:
                with self.assertRaises(ValueError):
                    ledger.write_links(path, [link(), extra])
            self.assertEqual(ledger.read_links(path), [link()])
            moved = path.with_name('other.json')
            ledger.link_path(path).rename(ledger.link_path(moved))
            with self.assertRaises(ValueError):
                ledger.read_links(moved)

class Integration(unittest.IsolatedAsyncioTestCase):
    restart = fixtures.TestService.restart
    scan = fixtures.TestService.scan
    request = fixtures.TestService.request

    def setUp(self):
        fixtures.TestService.setUp(self)
        self.a.clear()
        self.b.clear()
        self.a.insert(card('i'))
        self.b.insert(card('g'))
        self.local = Local(self.cfg, ('p','c'))

    async def proposal(self, **kw):
        group, = await self.scan()
        keepers = {c['book']:c['id'] for c in group['cards'] if c['fields']['UID'][0] in ('i','g')
                   and c['fields']['UID'][0] == c['book'][0]}
        return await self.request('preview', **self.scope, group=group['id'], keepers=keepers, choices={}, **kw)

    async def test_link_restart_restore(self):
        for consent in [False, 'true', 1]:
            with self.assertRaises(ValueError):
                await self.proposal(confirm_link=consent)
        result = await self.proposal(confirm_link=True)
        self.assertIn('Link', ' '.join(result['changes']))
        token = result['token']
        await self.request('apply', token=token)
        self.restart()
        self.assertEqual(await self.scan(), [])
        from uid_links import read_links
        self.assertEqual(read_links(self.local.guard), [link()])
        self.assertEqual(self.a['i'][0].uid, 'i')
        self.assertEqual(self.b['g'][0].uid, 'g')
        plan = await self.request('restore_preview', token=token, ids=[])
        self.assertIn('Unlink', ' '.join(plan['changes']))
        await self.request('restore',token=plan['token'])
        self.assertEqual(read_links(self.local.guard), [])
        self.assertEqual(len(await self.scan()), 1)

    async def test_missing_link_file_stops_sync(self):
        from uid_links import link_path
        token = (await self.proposal(confirm_link=True))['token']
        await self.request('apply', token=token)
        link_path(self.local.guard).unlink()
        with self.assertRaises(ValueError):
            self.local.links()

    async def test_links_keep_google_binding_and_block_destructive_maintenance(self):
        path = self.status / 'p.collections'
        url = 'https://www.googleapis.com/carddav/v1/principals/test/lists/main'
        path.write_text(path.read_text().replace('"collection": "b"', '"collection": "b", "url": "'+url+'"'))
        token = (await self.proposal(confirm_link=True))['token']
        await self.request('apply', token=token)
        (self.root / 'acc_g_card.token').unlink()
        self.assertEqual([x[-1] for x in self.s.google_bindings(self.cfg,'g').values()], [url])
        self.assertFalse(self.s.google_bindings(self.cfg,'other'))
        from dup_local import has_links, check_pair
        self.assertTrue(has_links(self.cfg,'p','c'))
        check_pair(self.cfg,'p',dict(self.cfg['pairs']['p'],name='new'))
        with self.assertRaises(ValueError):
            check_pair(self.cfg,'p',None)
        with self.assertRaises(ValueError):
            check_pair(self.cfg,'other',self.cfg['pairs']['p'])
        path.write_text(path.read_text().replace('/test/', '/other/'))
        with self.assertRaises(ValueError):
            self.s.google_bindings(self.cfg,'g')

    async def test_restart_between_status_and_sidecar(self):
        token = (await self.proposal(confirm_link=True))['token']
        with patch('dup_local.write_links',side_effect=OSError), self.assertRaises(ValueError):
            await self.request('apply',token=token)
        self.restart()
        self.assertTrue(self.s.blocked('p','c'))
        await self.request('resume',token=token)
        self.assertEqual(self.local.links(),[link()])

    async def test_personal_400(self):
        self.cfg['accounts']['i']['username']='a@example.com'
        for n in range(400):
            (self.a if n%2 else self.b).insert(card(str(n)))
        group, = await self.scan()
        for c in group['cards']:
            if c['fields']['UID'][0] in ('i','g'):
                await self.request('protect',**self.scope,id=c['id'],protected=True)
        token = (await self.proposal(confirm_link=True))['token']
        await self.request('apply',token=token)
        self.restart()
        self.assertEqual(self.local.links(),[link()])
        self.assertEqual((list(self.a),list(self.b)),(['i'],['g']))
        self.assertFalse(await self.scan())
    async def test_real_sync_after_merge(self):
        from contact_guard import protect, engine
        from contextlib import closing
        token = (await self.proposal(confirm_link=True))['token']
        await self.request('apply', token=token)
        for book, name in [(self.a, 'apple'), (self.b, 'google')]:
            from contextlib import nullcontext
            book.at_once = nullcontext
            book.read_only = False
            book.instance_name = name
        for book, uid, name in [(self.a, 'i', 'Alice'), (self.b, 'g', 'Sam')]:
            await book.update(uid, card(uid, name=name), book[uid][1])
            for _ in range(2):
                with closing(fixtures.SqliteStatus(str(self.path))) as status, protect(self.local.guard) as held:
                    await engine.sync(self.a, self.b, status, conflict_resolution='a wins')
                    self.assertFalse(held)
                self.assertEqual(self.local.links(), [link()])
                for side, expected in [(self.a,'i'),(self.b,'g')]:
                    self.assertEqual(list(side), [expected])
                    self.assertEqual(side[expected][0].uid, expected)
                    self.assertIn('FN:' + name, side[expected][0].raw)
    async def test_selective_restore_with_reused_google_uid(self):
        self.a.insert(card('g'))
        cards = (await self.scan())[0]['cards']
        displaced, = [c['id'] for c in cards if c['book']=='icloud' and c['fields']['UID']==['g']]
        token = (await self.proposal(confirm_link=True))['token']
        await self.request('apply',token=token)
        self.assertEqual(self.local.links(), [link()])
        restore = await self.request('restore_preview', token=token, ids=[displaced])
        await self.request('restore',token=restore['token'])
        self.assertEqual(self.local.links(), [])
        from contact_guard import digest, load_guard
        self.assertTrue({digest('g'), digest('i')} <= load_guard(self.local.guard))

    async def test_second_cleanup_preserves_first_link(self):
        from zipfile import ZipFile
        first = (await self.proposal(confirm_link=True))['token']
        await self.request('apply',token=first)
        self.a.insert(card('extra'))
        token = (await self.proposal(confirm_link=True))['token']
        await self.request('apply',token=token)
        with ZipFile(self.s.root/(token+'.zip')) as z:
            self.assertEqual(json.loads(z.read('links.json')), [link()])
            self.assertEqual(json.loads(z.read('manifest.json'))['links_after'], [link()])
        restore = await self.request('restore_preview',token=token,ids=[])
        await self.request('restore',token=restore['token'])
        self.assertEqual(self.local.links(), [link()])
    async def test_writes_blocked_after_link_and_on_missing_sidecar(self):
        from unittest.mock import AsyncMock, Mock
        from runner import Runner
        from uid_links import link_path
        import diagnose
        token = (await self.proposal(confirm_link=True))['token']
        await self.request('apply', token=token)
        runner = Runner(Mock(path=str(self.root/'db')), Mock())
        runner.store.get.return_value = self.cfg
        runner.duplicates.service = self.s
        runner._exec = AsyncMock()
        for missing in (False, True):
            if missing:
                link_path(self.local.guard).unlink()
            self.assertTrue(diagnose.probe_hold(self.cfg, 'p','c'))
            with self.assertRaisesRegex(ValueError, 'linked contacts'):
                await runner.clear('p','a',0,True,'c')
            with self.assertRaisesRegex(ValueError, 'linked contacts'):
                await runner.fix_uids('p','a','c',50,True)
        with patch('confgen.generate',return_value=('',{})), patch.object(runner,'_write_conf'):
            with self.assertRaisesRegex(ValueError, 'incomplete'):
                await runner._do_sync(1, self.cfg, 'p', 'c')
        runner._exec.assert_not_awaited()
    async def test_reconnect_cannot_bypass_links_without_journal(self):
        from dup_api import Maintenance
        from unittest.mock import Mock
        token = (await self.proposal(confirm_link=True))['token']
        await self.request('apply', token=token)
        runner = Mock()
        runner.store.get.return_value = self.cfg
        runner.db.path = str(self.root / 'fresh' / 'db')
        api = Maintenance(runner)
        with self.assertRaisesRegex(ValueError,'Cannot verify'):
            await api.verify_google('g',{}, {})
