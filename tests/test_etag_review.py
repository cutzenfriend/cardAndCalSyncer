import json
import unittest

import test_dup_core
import test_link_review
from contact_guard import digest
from dup_local import Local


class LinkedReview(unittest.IsolatedAsyncioTestCase):
    setUp = test_link_review.Review.setUp
    restart = test_link_review.Review.restart
    asyncSetUp = test_link_review.Review.asyncSetUp
    request = test_link_review.Review.request

    async def test_linked_uids_are_not_ordinary_contacts(self):
        self.keys.add(digest('etag-v1', 'google', 'g'))
        self.guard.write_text(json.dumps(sorted(self.keys)))
        result = await self.request('scan', **self.scope)
        self.assertEqual(len(result['held_links']), 1)
        self.assertEqual(result['etag_holds'], [])


class ETagReview(unittest.IsolatedAsyncioTestCase):
    setUp = test_dup_core.TestService.setUp
    restart = test_dup_core.TestService.restart

    scan = test_dup_core.TestService.scan
    request = test_dup_core.TestService.request
    preview = test_dup_core.TestService.preview

    def mark_survivor(self):
        guard = Local(self.cfg, ('p', 'c')).guard
        guard.parent.mkdir(exist_ok=True)
        keys = [digest('etag-v1', 'google', '1'), digest('1')]
        for kind, book in (('icloud', self.a), ('google', self.b)):
            keys.extend([digest(kind, 'href', '1'), digest(kind, 'content', book['1'][0].hash)])
        guard.write_text(json.dumps(sorted(keys)))
        return guard

    async def test_merge_preview_blocks_held_survivor(self):
        self.cfg['pairs']['p']['photo_policy'] = 'local'
        self.a.insert(test_dup_core.card('2'))
        self.mark_survivor()
        with self.assertRaisesRegex(ValueError, 'ETag'):
            await self.preview()

    async def test_merge_apply_rechecks_legacy_preview_before_writes(self):
        from unittest.mock import patch
        self.a.insert(test_dup_core.card('2'))
        guard = self.mark_survivor()
        before = self.a.copy(), self.b.copy(), guard.read_bytes()
        # A pre-fix preview already contains the hold, so snapshot equality passes.
        with patch('dup_core.check_merge_holds'):
            token = (await self.preview())['token']
        self.restart()
        with self.assertRaisesRegex(ValueError, 'ETag'):
            await self.request('apply', token=token)
        self.assertEqual((self.a, self.b, guard.read_bytes()), before)
        self.assertEqual(self.s.job(token)['status'], 'preview')

    async def test_merge_cannot_hide_missing_endpoint_by_linking(self):
        self.b.clear()
        self.b.insert(test_dup_core.card('g'))
        guard = Local(self.cfg, ('p', 'c')).guard
        guard.parent.mkdir(exist_ok=True)
        guard.write_text(json.dumps([digest('etag-v1', 'google', '1')]))
        group, = await self.scan()
        keepers = {c['book']: c['id'] for c in group['cards']}
        with self.assertRaisesRegex(ValueError, 'ETag'):
            await self.request('preview', **self.scope, group=group['id'], keepers=keepers,
                               choices={}, confirm_link=True)

    async def test_missing_marked_side(self):
        self.a.clear()
        guard = Local(self.cfg, ('p', 'c')).guard
        guard.parent.mkdir(exist_ok=True)
        guard.write_text(json.dumps([digest('etag-v1', 'icloud', '1')]))
        result = await self.s.call(self.cfg, 'scan', self.scope)
        self.assertEqual(result['etag_holds'], [dict(
            book='icloud', uid='1', label='Sam', differences=['Missing iCloud contact.'])])

    async def test_private_scan(self):
        guard = Local(self.cfg, ('p', 'c')).guard
        guard.parent.mkdir(exist_ok=True)
        markers = json.dumps([digest('etag-v1', 'google', '1'), digest('1')])
        guard.write_text(markers)
        result = await self.s.call(self.cfg, 'scan', self.scope)
        self.assertEqual(result.get('etag_holds'), [dict(
            book='google', uid='1', label='Sam', differences=['TEL: count changed'])])
        self.assertEqual(result['held_links'], [])
        self.assertEqual(guard.read_text(), markers)
