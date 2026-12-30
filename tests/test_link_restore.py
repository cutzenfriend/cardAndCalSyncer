import unittest
from unittest.mock import patch

from contact_guard import digest, load_guard
import test_uid_links as fixtures


class LinkRestore(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.Integration.setUp
    restart = fixtures.Integration.restart
    scan = fixtures.Integration.scan
    request = fixtures.Integration.request
    proposal = fixtures.Integration.proposal

    async def merge(self):
        token = (await self.proposal(confirm_link=True))['token']
        await self.request('apply', token=token)
        self.restart()
        self.assertEqual(self.local.links(), [fixtures.link()])
        return token

    async def displaced(self, book='icloud'):
        storage, uid = (self.a, 'g') if book == 'icloud' else (self.b, 'i')
        storage.insert(fixtures.card(uid))
        group, = await self.scan()
        key, = [c['id'] for c in group['cards']
                if c['book'] == book and c['fields']['UID'] == [uid]]
        token = await self.merge()
        self.assertNotIn(uid, storage)
        return token, key

    async def test_retained_link_blocks_selective_and_full_restore(self):
        await self.merge()
        token, key = await self.displaced()
        for ids in ([key], []):
            with self.subTest(ids=ids), self.assertRaisesRegex(ValueError, 'Linked contact'):
                await self.request('restore_preview', token=token, ids=ids)

    async def test_retained_link_blocks_reverse_collision(self):
        await self.merge()
        token, key = await self.displaced('google')
        with self.assertRaisesRegex(ValueError, 'Linked contact'):
            await self.request('restore_preview', token=token, ids=[key])

    async def test_old_preview_rechecked_before_archive_or_put(self):
        await self.merge()
        token, key = await self.displaced()
        # Persist an otherwise valid preview issued before the occupancy check.
        with patch('dup_write.check'):
            preview = await self.request('restore_preview', token=token, ids=[key])
        self.restart()
        with patch.object(self.a, '_put', wraps=self.a._put) as put:
            with self.assertRaisesRegex(ValueError, 'Linked contact'):
                await self.request('restore', token=preview['token'])
            put.assert_not_awaited()
        self.assertEqual(self.s.job(preview['token'])['status'], 'preview')
        self.assertFalse(self.s.blocked('p', 'c'))
        self.assertEqual(self.local.links(), [fixtures.link()])

    async def test_first_merge_full_restore_unlinks_and_quarantines(self):
        token, _ = await self.displaced('google')
        preview = await self.request('restore_preview', token=token, ids=[])
        self.assertIn('Unlink', ' '.join(preview['changes']))
        await self.request('restore', token=preview['token'])
        self.assertEqual(self.local.links(), [])
        self.assertIn('i', self.b)
        self.assertTrue({digest('i'), digest('g')} <= load_guard(self.local.guard))
