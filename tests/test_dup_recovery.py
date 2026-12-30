import json
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from vdirsyncer.storage.dav import CardDAVStorage
import test_dup_core as fixtures
from test_dup_core import card


class Session:
    url = 'https://example.invalid/a/'
    hidden = lost = False
    status = 403

    def __init__(self):
        self.gets = []

    def get_default_headers(self):
        return {}

    async def request(self, method, href, **kw):
        if method == 'GET':
            self.gets.append(href)
            return SimpleNamespace(status=self.status)
        xml = ''
        if method == 'DELETE':
            self.hidden = True
            if self.lost:
                raise TimeoutError()
            xml = f'<response><href>{href}</href><status>HTTP/1.1 403 Forbidden</status></response>'
        else:
            for uid in ('1', '2'):
                path = '/a/' + uid + '.vcf'
                if method == 'REPORT' and path.encode() not in kw['data']:
                    continue
                if self.hidden and uid == '2':
                    xml += f'<response><href>{path}</href><status>HTTP/1.1 403 Forbidden</status></response>'
                    continue
                xml += (f'<response><href>{path}</href><propstat><prop><getcontenttype>text/vcard</getcontenttype>'
                        f'<getetag>"1"</getetag><C:address-data>{card(uid).raw}</C:address-data></prop>'
                        '<status>HTTP/1.1 200 OK</status></propstat></response>')
        body = f'<multistatus xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">{xml}</multistatus>'
        return SimpleNamespace(status=207, content=SimpleNamespace(read=AsyncMock(return_value=body.encode())))


class Recovery(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.TestService.setUp
    restart = fixtures.TestService.restart
    scan = fixtures.TestService.scan
    request = fixtures.TestService.request
    preview = fixtures.TestService.preview

    async def hidden_delete(self, lost):
        self.a = object.__new__(CardDAVStorage)
        self.a.use_vcard_4 = False
        session = self.a.session = Session()
        session.lost = lost
        token = (await self.preview())['token']
        with self.assertRaises(ValueError):
            await self.request('apply', token=token)
        self.restart()
        for session.status in (403, 200, 207):
            with self.assertRaises(ValueError):
                await self.request('resume', token=token)
            self.assertTrue(self.s.blocked('p'))
            self.assertEqual(self.s.progress()[0]['done'], 2)
        session.status = 404
        await self.request('resume', token=token)
        self.assertFalse(self.s.holds())
        self.assertEqual(set(session.gets), {'/a/2.vcf'})

    async def test_delete_207(self):
        await self.hidden_delete(False)

    async def test_delete_lost_ack(self):
        await self.hidden_delete(True)

    async def unexpected_peer(self, lost):
        self.b.clear()
        self.a.insert(card('2'))
        self.a.insert(card('3'))
        token = (await self.preview())['token']
        delete = self.a.delete

        async def change(*args):
            await delete(*args)
            self.b.insert(card('1', name='Other', mail='other@example.com'))
            if lost:
                raise TimeoutError()

        self.a.delete = change
        with self.assertRaises(ValueError):
            await self.request('apply', token=token)
        self.restart()
        self.a.delete = delete
        previous = dict(self.a)
        with self.assertRaises(ValueError):
            await self.request('resume', token=token)
        self.assertEqual(self.a, previous)
        self.assertTrue(self.s.blocked('p'))

    async def test_unexpected_peer_on_resume(self):
        await self.unexpected_peer(True)

    async def test_unexpected_peer_at_final(self):
        await self.unexpected_peer(False)

    async def test_restore_lists_removed_properties(self):
        self.a.insert(card('2', 'NOTE:only here\r\n'))
        token = (await self.preview())['token']
        await self.request('apply', token=token)
        plan = await self.request('restore_preview', token=token, ids=[])
        self.assertRegex(' '.join(plan['changes']), r'(?i)remove[^:]*: [^;]*NOTE')

    async def test_protected_history_and_restore(self):
        self.a.insert(card('1', 'X-ABME:1\r\n'))
        self.a.insert(card('2'))
        group, = await self.scan()
        protected, = [c['id'] for c in group['cards'] if c['protected']]
        token = (await self.preview())['token']
        await self.request('apply', token=token)
        entry, = self.s.history()['items']
        self.assertTrue(entry['can_restore'])
        self.assertIs(entry.get('can_restore_all'), False)
        for c in entry['cards']:
            self.assertIs(c.get('restorable'), c['id'] != protected)
        for ids in ([], [protected]):
            with self.assertRaisesRegex(ValueError, 'protected'):
                await self.request('restore_preview', token=token, ids=ids)
        safe = [c['id'] for c in entry['cards'] if c['restorable']]
        plan = await self.request('restore_preview', token=token, ids=safe)
        await self.request('restore', token=plan['token'])
        self.assertIn('2', self.a)

    async def test_saved_protection_survives_absence(self):
        self.a.insert(card('2'))
        token = (await self.preview())['token']
        await self.request('apply', token=token)
        self.a.insert(card('2'))
        group, = await self.scan()
        selected, = [c['id'] for c in group['cards'] if c['fields']['UID'] == ['2']]
        await self.request('protect', **self.scope, id=selected, protected=True)
        del self.a['2']
        with self.assertRaisesRegex(ValueError, 'protected'):
            await self.request('restore_preview', token=token, ids=[selected])

    async def test_noop_keeper_revision_race(self):
        self.a.insert(card('2'))
        token = (await self.preview())['token']
        get = self.a.get_multi

        async def changed(hrefs):
            if hrefs == ['1']:
                self.a['1'] = self.a['1'][0], '"9"'
            async for row in get(hrefs):
                yield row

        with patch.object(self.a, 'get_multi', changed), self.assertRaises(ValueError):
            await self.request('apply', token=token)
        self.assertIn('2', self.a)

    async def normalized(self, protected=False, first=False):
        self.a.insert(card('2', 'NOTE:unique\r\n'))
        if protected:
            self.b.insert(card('1', 'X-ABME:1\r\n'))
        group, = await self.scan()
        plan = await self.request('preview', **self.scope, group=group['id'], choices={},
            keepers={c['book']:c['id'] for c in group['cards'] if c['recommended']},
            confirm_protected=True)
        book = self.a if first else self.b
        original = book['1'][0]
        update = book.update
        expected = []

        async def normalize(href, item, tag):
            expected.append(item)
            ack = await update(href, fixtures.Item(item.raw.replace('NOTE:unique', 'NOTE:normalized')), tag)
            return ack if protected else None

        with patch.object(book, 'update', normalize), self.assertRaisesRegex(ValueError, 'Provider changed'):
            await self.request('apply', token=plan['token'])
        self.restart()
        return plan['token'], original, expected[0]

    async def test_no_ack_resume_exact_original_with_new_version(self):
        token, original, expected = await self.normalized()
        for item, tag in [(self.b['1'][0], '"2"'), (expected, '"2"'), (original, 'W/"3"'),
                          (fixtures.Item(expected.raw.replace('END:', 'REV:foreign\r\nEND:')), '"4"')]:
            self.b['1'] = item, tag
            with self.assertRaises(ValueError):
                await self.request('resume', token=token, confirm=True)
            self.assertEqual(self.b['1'], (item, tag))
            self.assertIn('2', self.a)
            self.assertTrue(self.s.holds())
        self.b['1'] = original, '"5"'
        await self.request('resume', token=token, confirm=True)
        self.assertEqual((self.b['1'][0].raw, self.b['1'][1]), (expected.raw, '"6"'))
        self.assertFalse(self.s.holds())
        self.assertNotIn('2', self.a)

    async def test_protected_observed_only_accepts_manual_target(self):
        token, original, expected = await self.normalized(protected=True)
        with patch.object(self.b, 'update', AsyncMock()) as update:
            for item, tag in [(self.b['1'][0], '"2"'), (original, '"3"')]:
                self.b['1'] = item, tag
                with self.assertRaises(ValueError):
                    await self.request('resume', token=token, confirm=True)
                self.assertIn('2', self.a)
            self.b['1'] = expected, '"4"'
            await self.request('resume', token=token, confirm=True)
            update.assert_not_awaited()
        self.assertEqual(self.b['1'], (expected, '"4"'))
        self.assertNotIn('2', self.a)
        self.assertFalse(self.s.holds())

    async def test_repaired_version_rechecked_before_next_put(self):
        token, _, expected = await self.normalized(first=True)
        self.a['1'] = expected, '"3"'
        get = self.a.get_multi

        async def changed(hrefs):
            if hrefs == ['1']:
                self.a['1'] = expected, '"4"'
            async for row in get(hrefs):
                yield row

        previous = dict(self.b)
        with patch.object(self.a, 'get_multi', changed), self.assertRaises(ValueError):
            await self.request('resume', token=token, confirm=True)
        self.assertEqual(self.b, previous)
        self.assertIn('2', self.a)
        self.assertTrue(self.s.holds())

    async def test_pending_history_does_not_offer_impossible_restore(self):
        token, _, _ = await self.normalized()
        entry, = self.s.history()['items']
        self.assertFalse(entry['can_restore_all'])
        self.assertFalse(entry['can_restore'])
        self.assertTrue(entry['can_resume'])
        self.assertIn('manifest.json', entry['resume_hint'])
        self.assertNotIn('NOTE:', json.dumps(entry))
        with self.assertRaises(ValueError):
            await self.request('restore_preview', token=token, ids=[])

    async def interrupted(self, race=False):
        self.a.insert(card('2', 'NOTE:only here\r\n'))
        token = (await self.preview())['token']
        update = self.b.update

        async def normalize(href, item, tag):
            ack = await update(href, card('1'), tag)
            if race:
                await update(href, card('1', 'NOTE:new\r\n'), ack)
            return ack

        with patch.object(self.b, 'update', normalize), self.assertRaises(ValueError):
            await self.request('apply', token=token)
        self.restart()
        return token

    async def test_recover_normalized_merge(self):
        token = await self.interrupted()
        original = self.s.download(token).read_bytes()
        item, = self.s.history()['items']
        self.assertTrue(item.get('can_restore_all'))
        self.assertTrue(item['can_restore'])
        with self.assertRaises(ValueError):
            await self.request('restore_preview', token=token, ids=[item['cards'][0]['id']])
        preview = await self.request('restore_preview', token=token, ids=[])
        restore = preview['token']
        self.assertIn('NOTE', ' '.join(preview['changes']))
        payload = json.loads(self.s.job(restore)['payload'])
        self.assertEqual([c['uid'] for c in payload['before']], ['1', '1'])
        self.assertTrue(self.s.blocked('p'))
        with patch('dup_state.atomic', side_effect=OSError()), self.assertRaises(ValueError):
            await self.request('restore', token=restore)
        self.assertEqual(self.s.job(token)['status'], 'failed')
        update = self.a.update

        async def lost(*args):
            await update(*args)
            raise TimeoutError()

        with patch.object(self.a, 'update', lost), self.assertRaises(ValueError):
            await self.request('restore', token=restore)
        self.restart()
        self.assertEqual(self.s.holds(), [self.scope])
        self.assertEqual([r['token'] for r in self.s.history()['items'] if r['can_resume']], [restore])
        with self.assertRaises(ValueError):
            await self.request('resume', token=token)
        await self.request('resume', token=restore)
        self.assertFalse(self.s.holds())
        self.assertEqual(self.s.download(token).read_bytes(), original)
        self.assertTrue(self.s.download(restore).is_file())
        self.assertNotIn('NOTE:', self.a['1'][0].raw)
        self.assertIn('NOTE:', self.a['2'][0].raw)
        self.assertFalse(any(i['can_restore'] for i in self.s.history()['items']))

    async def test_recovery_rechecks_version(self):
        token = await self.interrupted()
        preview = await self.request('restore_preview', token=token, ids=[])
        await self.b.update('1', card('1', 'NOTE:other\r\n'), self.b['1'][1])
        for action, key in [('restore', preview['token']), ('restore_preview', token)]:
            with self.assertRaises(ValueError):
                await self.request(action, token=key, ids=[])
        self.assertTrue(self.s.blocked('p'))
        self.assertIn('NOTE:other', self.b['1'][0].raw)

    async def test_no_recovery_over_foreign_readback(self):
        token = await self.interrupted(race=True)
        with self.assertRaises(ValueError):
            await self.request('restore_preview', token=token, ids=[])
        self.assertTrue(self.s.blocked('p'))
