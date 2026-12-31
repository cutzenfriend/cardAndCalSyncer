import json
import unittest
from contextlib import closing

import test_dup_core
from contact_guard import digest, load_guard
from dup_core import inventory
from dup_local import Local


class Resolution(unittest.IsolatedAsyncioTestCase):
    setUp = test_dup_core.TestService.setUp
    restart = test_dup_core.TestService.restart

    async def asyncSetUp(self):
        self.local = Local(self.cfg, ('p', 'c'))
        self.books = dict(icloud=self.a, google=self.b)
        self.rows = await inventory(self.books)
        self.pair = self.cfg['pairs']['p']
        self.pair['collections'][0].extend(['both', 'b wins'])
        self.keys = {digest('1'), digest('etag-v1', 'google', '1'),
                     digest('etag-isolated-v1', '1'),
                     *(digest(k, 'href', '1') for k in self.books)}
        self.local.guard.parent.mkdir(exist_ok=True)
        self.local.guard.write_text(json.dumps(sorted(self.keys | {digest('other')})))
        with closing(self.local.connect()) as db, db:
            db.execute('INSERT INTO status VALUES(?,?,?,?,?,?,?)',
                       ('1', '1', '1', self.a['1'][0].hash, 'old', '"1"', '"1"'))

    def options(self):
        import etag_review
        return etag_review.options(self.local, self.rows, [], self.pair.get('photo_policy', 'sync'))

    async def test_only_complete_unambiguous_holds(self):
        entry = self.options()['1']
        self.assertRegex(entry['id'], '^[0-9a-f]{64}$')
        self.assertEqual(entry['winner'], 'google')
        self.assertTrue(entry['can_resolve'] and entry['can_accept'])
        for field, value in [('etag', 'W/"1"'), ('href', 'moved'), ('uid', 'new')]:
            prev = self.rows[0][field]
            self.rows[0][field] = value
            self.assertEqual(self.options(), {})
            self.rows[0][field] = prev
        self.local.guard.write_text(json.dumps(sorted(self.keys | {digest('etag-overlap-v1', '1')})))
        self.assertEqual(self.options(), {})
        self.local.guard.write_text(json.dumps(sorted(self.keys)))
        self.path.unlink()
        self.assertEqual(self.options(), {})

    async def test_legacy_requires_separate_consent(self):
        legacy = self.keys - {digest('etag-isolated-v1', '1')}
        self.local.guard.write_text(json.dumps(sorted(legacy)))
        self.assertTrue(self.options()['1'].get('legacy'))
        preview = await self.request('winner')
        self.assertIn('legacy UID hold may overlap', str(preview))
        before = self.a.copy()
        for extra in ({}, {'confirm_legacy': 1}, {'confirm_legacy': False}):
            with self.assertRaises(ValueError):
                await self.request('winner', preview['token'], **extra)
            self.assertEqual(self.a, before)
            self.assertEqual(load_guard(self.local.guard), legacy)
        await self.request('winner', preview['token'], confirm_legacy=True)
        self.assertFalse(self.local.guard.exists())

    async def request(self, mode, token=None, identity=None, **extra):
        import etag_review
        data = dict(self.scope, mode=mode, id=identity or self.options()['1']['id'])
        if token:
            data.update(token=token, confirm=True, **extra)
        return await etag_review.review(self.s, self.local, self.rows, [self.local.scope], 'binding',
                                        'etag_resolve' if token else 'etag_preview', data, self.books)

    async def test_accept_only_changes_baseline(self):
        original = self.a.copy(), self.b.copy()
        identity = self.options()['1']['id']
        preview = await self.request('accept')
        self.assertIn('+49 123-45678', str(preview['changes']))
        await self.request('accept', preview['token'])
        self.assertEqual((self.a, self.b), original)
        self.assertEqual(load_guard(self.local.guard), {digest('other')})
        with closing(self.local.connect()) as db:
            self.assertEqual(self.local.review_status(db)['1'][3:5],
                             (self.a['1'][0].hash, self.b['1'][0].hash))
        with self.assertRaises(ValueError):
            await self.request('accept', preview['token'], identity)

    async def test_winner_conditional_update_with_private_backup_and_local_photo(self):
        self.pair['photo_policy'] = 'local'
        self.a.insert(test_dup_core.card('1', 'TEL:+49 123-45678\r\nPHOTO:private-image\r\n'))
        self.rows = await inventory(self.books)
        preview = await self.request('winner')
        self.assertIn('Google', preview['summary'])
        self.assertNotIn('private-image', str(preview))
        update = self.a.update

        async def verify(href, item, tag):
            backup, = self.s.root.glob('etag-*.json')
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
            self.assertEqual([c['raw'] for c in json.loads(backup.read_text())['before']],
                             [c['raw'] for c in self.rows])
            return await update(href, item, tag)

        self.a.update = verify
        await self.request('winner', preview['token'])
        item, tag = self.a['1']
        self.assertEqual(tag, '"2"')
        self.assertNotIn('TEL:', item.raw)
        self.assertIn('PHOTO:private-image', item.raw)
        self.assertEqual(load_guard(self.local.guard), {digest('other')})

    async def test_lost_response_never_replays(self):
        preview = await self.request('winner')
        update = self.a.update
        calls = []

        async def lost(*args):
            calls.append(args)
            await update(*args)
            raise TimeoutError('secret')

        self.a.update = lost
        for _ in range(2):
            with self.assertRaises(ValueError) as caught:
                await self.request('winner', preview['token'])
            self.assertNotIn('secret', str(caught.exception))
        self.assertEqual(len(calls), 1)
        self.assertTrue(self.keys <= load_guard(self.local.guard))

    async def test_accept_persists_local_photo_projection_for_next_edit(self):
        from linked_sync import without_photo
        self.pair['photo_policy'] = 'local'
        self.b.insert(test_dup_core.card('1', 'PHOTO:private\r\n'))
        self.rows = await inventory(self.books)
        preview = await self.request('accept')
        await self.request('accept', preview['token'])
        with closing(self.local.connect()) as db:
            item = self.b['1'][0]
            self.assertEqual(db.execute('SELECT shared_hash FROM photo_projection WHERE full_hash=?',
                                        (item.hash,)).fetchone(), (without_photo(item).hash,))

    async def test_missing_linked_endpoint_disables_review(self):
        import etag_review
        links = [dict(icloud=dict(href='x', uid='x'), google=dict(href='y', uid='y'))]
        self.assertEqual(etag_review.options(self.local, self.rows, links, 'sync'), {})

    async def test_no_write_when_equal(self):
        self.a['1'] = self.b['1']
        self.rows = await inventory(self.books)
        preview = await self.request('winner')
        await self.request('winner', preview['token'])
        self.assertEqual(self.a, self.b)
        self.assertFalse(list(self.s.root.glob('etag-*.json')))

    async def test_raw_changed_with_same_tag_before_put(self):
        preview = await self.request('winner')
        self.a.insert(test_dup_core.card('1', 'NOTE:edited\r\n'))
        with self.assertRaises(ValueError):
            await self.request('winner', preview['token'])
        self.assertIn('edited', self.a['1'][0].raw)
        self.assertTrue(self.keys <= load_guard(self.local.guard))

    async def test_target_edit_while_reading_winner_prevents_backup_and_put(self):
        preview = await self.request('winner')
        get = self.b.get_multi

        async def change(hrefs):
            self.a.insert(test_dup_core.card('1', 'NOTE:unseen\r\n'))
            async for row in get(hrefs):
                yield row

        self.b.get_multi = change
        with self.assertRaisesRegex(ValueError, 'Contact changed'):
            await self.request('winner', preview['token'])
        self.assertIn('unseen', self.a['1'][0].raw)
        self.assertEqual(self.a['1'][1], '"1"')
        self.assertFalse(list(self.s.root.glob('etag-*.json')))
        self.assertTrue(self.keys <= load_guard(self.local.guard))

    async def test_source_change_during_target_read_prevents_put(self):
        from unittest.mock import AsyncMock
        preview = await self.request('winner')
        get = self.a.get_multi
        self.a.update = AsyncMock(wraps=self.a.update)

        async def change(hrefs):
            self.b.insert(test_dup_core.card('1', 'NOTE:sourceChanged\r\n'))
            async for row in get(hrefs):
                yield row

        self.a.get_multi = change
        with self.assertRaises(ValueError):
            await self.request('winner', preview['token'])
        self.a.update.assert_not_awaited()
        self.assertTrue(self.keys <= load_guard(self.local.guard))

    async def test_same_tag_target_edit_during_backup_prevents_put(self):
        from unittest.mock import patch, AsyncMock
        from dup_local import atomic
        preview = await self.request('winner')

        def changed(path, data):
            atomic(path, data)
            self.a.insert(test_dup_core.card('1', 'NOTE:unseen\r\n'))

        self.a.update = AsyncMock(wraps=self.a.update)
        with patch('etag_review.atomic', changed), self.assertRaises(ValueError):
            await self.request('winner', preview['token'])
        self.a.update.assert_not_awaited()
        self.assertIn('unseen', self.a['1'][0].raw)
        self.assertTrue(self.keys <= load_guard(self.local.guard))

    async def test_bad_readback_keeps_hold(self):
        preview = await self.request('winner')

        async def changed(href, item, tag):
            self.a[href] = test_dup_core.card('1', 'NOTE:other\r\n'), '"2"'
            return '"2"'

        self.a.update = changed
        with self.assertRaises(ValueError):
            await self.request('winner', preview['token'])
        self.assertTrue(self.keys <= load_guard(self.local.guard))
        with closing(self.local.connect()) as db:
            self.assertEqual(self.local.review_status(db)['1'][4], 'old')

    async def test_protection_and_invalid_priority(self):
        self.rows[0]['protected'] = True
        self.assertFalse(self.options()['1']['can_resolve'])
        with self.assertRaises(ValueError):
            await self.request('winner')
        self.pair['collections'][0][-1] = 'manual'
        self.assertEqual(self.options(), {})

    async def test_mode_and_priority_bound_to_preview(self):
        preview = await self.request('accept')
        with self.assertRaises(ValueError):
            await self.request('winner', preview['token'])
        self.pair['collections'][0][-1] = 'a wins'
        with self.assertRaises(ValueError):
            await self.request('accept', preview['token'])
        self.assertTrue(self.keys <= load_guard(self.local.guard))
