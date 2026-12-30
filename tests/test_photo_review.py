import unittest
import json
from test_dup_core import card
import test_link_review as review
import test_uid_links as fixtures
from contact_guard import load_guard


class PhotoMerge(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.Integration.setUp
    restart = fixtures.Integration.restart
    request = fixtures.Integration.request
    scan = fixtures.Integration.scan
    proposal = fixtures.Integration.proposal

    async def test_merge_keeps_distinct_local_photos(self):
        self.cfg['pairs']['p']['photo_policy'] = 'local'
        for book, uid, photo in [(self.a, 'i', 'YQ=='), (self.b, 'g', 'Yg==')]:
            await book.update(uid, card(uid, f'PHOTO;ENCODING=b:{photo}\r\n'), book[uid][1])
        group, = await self.scan()
        self.assertNotIn('PHOTO', group['conflicts'])
        result = await self.proposal(confirm_link=True)
        await self.request('apply', token=result['token'])
        self.assertIn('YQ==', self.a['i'][0].raw)
        self.assertIn('Yg==', self.b['g'][0].raw)

    async def test_no_copy_or_discard_of_extra_photo(self):
        self.cfg['pairs']['p']['photo_policy'] = 'local'
        self.a.insert(card('x', 'PHOTO;ENCODING=b:YQ==\r\n'))
        with self.assertRaisesRegex(ValueError, 'photo'):
            await self.proposal(confirm_link=True)

    async def test_changed_policy_invalidates_merge_preview(self):
        result = await self.proposal(confirm_link=True)
        self.cfg['pairs']['p']['photo_policy'] = 'local'
        with self.assertRaisesRegex(ValueError, 'policy'):
            await self.request('apply', token=result['token'])


class PhotoReview(unittest.IsolatedAsyncioTestCase):
    setUp = review.Review.setUp
    asyncSetUp = review.Review.asyncSetUp
    restart = review.Review.restart
    request = review.Review.request
    held = review.Review.held
    preview = review.Review.preview

    async def test_policy_change_needs_new_scan_and_confirmation(self):
        pair = self.cfg['pairs']['p']
        old = await self.preview()
        pair['photo_policy'] = 'local'
        with self.assertRaisesRegex(ValueError, 'Scan again'):
            await self.request('release', **old)
        self.assertEqual(load_guard(self.guard), self.keys)

    async def test_one_sided_photo_review_only_with_explicit_policy(self):
        await self.a.update('i', card('i', 'PHOTO;ENCODING=b:ZGF0YQ==\r\n'), self.a['i'][1])
        self.assertFalse((await self.held())['can_release'])
        self.cfg['pairs']['p']['photo_policy'] = 'local'
        entry = await self.held()
        self.assertTrue(entry['can_release'], entry)
        self.assertTrue(entry['details'])
        self.assertNotIn('ZGF0YQ', json.dumps(entry))
        before = self.a['i'], self.b['g']
        data = await self.preview()
        await self.request('release', **data)
        self.assertFalse(self.guard.exists())
        self.assertEqual(before, (self.a['i'], self.b['g']))