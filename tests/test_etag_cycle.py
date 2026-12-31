"""Exercise the real planner, service and durable state across restarts."""
from contextlib import closing
import json
import unittest

from vdirsyncer.storage.memory import MemoryStorage
from vdirsyncer.sync import SqliteStatus, sync

from contact_guard import digest, load_guard, protect
from dup_local import Local
import test_dup_core as fixture


class QuotedBook(MemoryStorage):
    async def update(self, href, item, etag):
        tag = await super().update(href, item, etag)
        self.items[href] = (f'"{tag}"', item)
        return self.items[href][0]


class Cycle(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.TestService.setUp
    restart = fixture.TestService.restart
    async def request(self, action, **data):
        from unittest.mock import Mock, AsyncMock
        request = Mock(headers={'content-type': 'application/json'}, json=AsyncMock(return_value=data))
        self.r.duplicates.service = self.s
        response = await self.main.duplicates_action(action, request, 'local')
        self.assertIn('no-store', response.headers['cache-control'])
        return json.loads(response.body)

    async def run_pair(self):
        with closing(SqliteStatus(str(self.path))) as status, protect(self.guard, photo_policy='local'):
            await sync(self.a, self.b, status, conflict_resolution='a wins')

    async def asyncSetUp(self):
        import test_stop
        test_stop.StopTests.setUp(self)
        pair = self.cfg['pairs']['p']
        pair.update(photo_policy='local', conflict_resolution='b wins')
        pair['collections'][0].extend(['both', 'a wins'])
        self.r.store.save(self.cfg)
        self.guard = Local(self.cfg, ('p', 'c')).guard
        self.a, self.b = QuotedBook(), QuotedBook()
        for book in (self.a, self.b):
            book.items['1'] = ('"1"', fixture.card('1', 'NOTE:First\r\n'))
        await self.run_pair()
        self.b.items['1'] = ('"1"', fixture.card('1', 'NOTE:Other\r\nPHOTO:local\r\n'))

    async def test_preexisting_uid_hold_never_becomes_releasable(self):
        self.guard.parent.mkdir(exist_ok=True)
        self.guard.write_text(json.dumps([digest('1')]))
        await self.run_pair()
        self.assertIn(digest('etag-overlap-v1', '1'), load_guard(self.guard))
        self.assertNotIn(digest('etag-isolated-v1', '1'), load_guard(self.guard))

    async def test_never_backfill_legacy_provenance(self):
        await self.run_pair()
        marker = digest('etag-isolated-v1', '1')
        keys = load_guard(self.guard)
        self.assertIn(marker, keys)
        self.guard.write_text(json.dumps(sorted(keys - {marker})))
        await self.run_pair()
        self.assertNotIn(marker, load_guard(self.guard))
        entry, = (await self.request('scan', **self.scope))['etag_holds']
        self.assertTrue(entry.get('legacy'))

    async def test_legacy_not_releasable_with_visible_content_collision(self):
        await self.run_pair()
        keys = load_guard(self.guard) - {digest('etag-isolated-v1', '1')}
        self.guard.write_text(json.dumps(sorted(keys | {digest('2')})))
        self.b.items['2'] = ('"2"', fixture.card('2', 'NOTE:Other\r\nPHOTO:other\r\n'))
        entry, = (await self.request('scan', **self.scope))['etag_holds']
        self.assertNotIn('winner', entry)
        await self.run_pair()
        del self.b.items['2']
        await self.run_pair()
        self.assertIn(digest('etag-overlap-v1', '1'), load_guard(self.guard))

    async def test_new_unclaimed_content_during_hold(self):
        await self.run_pair()
        self.b.items['1'] = ('"1"', fixture.card('1', 'NOTE:Fresh\r\nPHOTO:local\r\n'))
        await self.run_pair()
        self.restart()
        await self.resolve('winner')
        await self.check_edits('Fresh', 'First')

    async def test_disappeared_foreign_owner_during_hold(self):
        self.guard.parent.mkdir(exist_ok=True)
        self.guard.write_text(json.dumps([digest('2'), digest('google', 'href', '2')]))
        silent = self.b.items['1']
        self.b.items['1'] = self.a.items['1']
        self.b.items['2'] = ('"2"', fixture.card('2', 'NOTE:Foreign\r\nPHOTO:different\r\n'))
        await self.run_pair()
        del self.b.items['2']
        self.b.items['1'] = silent
        await self.run_pair()
        entry, = (await self.request('scan', **self.scope))['etag_holds']
        self.assertTrue(entry['can_resolve'])
        self.b.items['1'] = ('"1"', fixture.card('1', 'NOTE:Foreign\r\nPHOTO:local\r\n'))
        self.restart()
        for _ in range(3):
            entry, = (await self.request('scan', **self.scope))['etag_holds']
            self.assertNotIn('winner', entry)
            await self.run_pair()
        self.assertIn(digest('etag-overlap-v1', '1'), load_guard(self.guard))
        self.assertIn('NOTE:First', self.a.items['1'][1].raw)
        self.assertIn(digest('2'), load_guard(self.guard))

    async def test_preexisting_unchanged_content_is_not_isolated(self):
        self.guard.parent.mkdir(exist_ok=True)
        self.guard.write_text(json.dumps([digest('icloud', 'content', self.a.items['1'][1].hash)]))
        await self.run_pair()
        self.assertIn(digest('etag-overlap-v1', '1'), load_guard(self.guard))
        self.assertNotIn(digest('etag-isolated-v1', '1'), load_guard(self.guard))

    async def resolve(self, mode, winner='icloud', legacy=False):
        await self.run_pair()
        if legacy:
            keys = load_guard(self.guard) - {digest('etag-isolated-v1', '1')}
            self.guard.write_text(json.dumps(sorted(keys)))
            await self.run_pair()
        entry, = (await self.request('scan', **self.scope))['etag_holds']
        self.assertEqual(entry.get('winner'), winner)
        selection = dict(self.scope, id=entry['id'], mode=mode)
        plan = await self.request('etag_preview', **selection)
        self.restart()
        if legacy:
            from fastapi import HTTPException
            with self.assertRaises(HTTPException) as caught:
                await self.request('etag_resolve', **selection, token=plan['token'], confirm=True)
            self.assertEqual(caught.exception.status_code, 409)
            self.assertEqual(load_guard(self.guard), keys)
            selection['confirm_legacy'] = True
        await self.request('etag_resolve', **selection, token=plan['token'], confirm=True)
        self.assertFalse((await self.request('scan', **self.scope))['etag_holds'])
        before = self.a.items.copy(), self.b.items.copy()
        for _ in range(2):
            await self.run_pair()
            self.assertEqual(before, (self.a.items, self.b.items))
        target = self.b if winner == 'icloud' else self.a
        self.assertIn('PHOTO:local', target.items['1'][1].raw)

    async def revert(self, reverse=False, legacy=False):
        if reverse:
            self.a.items['1'], self.b.items['1'] = self.b.items['1'], self.a.items['1']
            self.cfg['pairs']['p']['collections'][0][-1] = 'b wins'
            self.r.store.save(self.cfg)
        dst, src = (self.a, self.b) if reverse else (self.b, self.a)
        original = dst.items['1'][1]
        await self.resolve('winner', 'google' if reverse else 'icloud', legacy)
        await dst.update('1', original, dst.items['1'][0])
        await self.run_pair()
        self.assertIn('NOTE:Other', src.items['1'][1].raw)
        before = self.a.items.copy(), self.b.items.copy()
        await self.run_pair()
        self.assertEqual(before, (self.a.items, self.b.items))
        self.assertNotIn(digest('1'), load_guard(self.guard))

    async def check_edits(self, *notes):
        for note in notes:
            item = fixture.card('1', f'NOTE:{note}\r\nPHOTO:local\r\n')
            await self.b.update('1', item, self.b.items['1'][0])
            await self.run_pair()
            self.assertIn(f'NOTE:{note}\r\n', self.a.items['1'][1].raw)
            before = self.a.items.copy(), self.b.items.copy()
            await self.run_pair()
            self.assertEqual(before, (self.a.items, self.b.items))
            self.assertNotIn(digest('1'), load_guard(self.guard))

    async def test_new_then_verified_target_then_original(self):
        await self.resolve('winner')
        await self.check_edits('New', 'First', 'Other')

    async def test_pre_upgrade_return_markers_without_owner_stay_blocked(self):
        from contact_guard import content_origin, reviewed_content
        from linked_sync import without_photo
        original = self.b.items['1'][1]
        await self.resolve('winner')
        # b222bd9d persisted return markers without tracking content ownership.
        keys = set()
        for value in {original.hash, without_photo(original).hash}:
            keys.add(digest('google', 'content', value))
            keys.update(reviewed_content('1', 'google', '1', value))
            self.assertEqual(content_origin(keys, '1', 'google', '1', value), 'unknown')
        self.guard.write_text(json.dumps(sorted(keys)))
        self.restart()
        await self.check_edits('New')
        await self.b.update('1', original, self.b.items['1'][0])
        before = self.a.items.copy(), self.b.items.copy()
        for _ in range(2):
            await self.run_pair()
            self.assertEqual(before, (self.a.items, self.b.items))
            self.assertIn(digest('1'), load_guard(self.guard))

    async def test_second_silent_edit_resolves_and_keeps_own_grants(self):
        await self.resolve('winner')
        self.b.items['1'] = (self.b.items['1'][0], fixture.card('1', 'NOTE:NewSilent\r\nPHOTO:local\r\n'))
        for _ in range(2):
            await self.run_pair()
            keys = load_guard(self.guard)
            self.assertNotIn(digest('etag-overlap-v1', '1'), keys)
            self.assertIn(digest('etag-isolated-v1', '1'), keys)
        await self.resolve('winner')
        self.assertIn('NOTE:First', self.b.items['1'][1].raw)
        await self.check_edits('Other', 'First', 'NewSilent')
        await self.a.update('1', fixture.card('1', 'NOTE:First\r\n'), self.a.items['1'][0])
        await self.run_pair()
        self.assertIn('NOTE:First', self.b.items['1'][1].raw)
        self.assertNotIn(digest('1'), load_guard(self.guard))

    async def test_independent_uid_hold_blocks_repeat_release(self):
        await self.resolve('winner')
        self.guard.write_text(json.dumps(sorted(load_guard(self.guard) | {digest('1')})))
        self.b.items['1'] = (self.b.items['1'][0], fixture.card('1', 'NOTE:Other\r\nPHOTO:local\r\n'))
        await self.run_pair()
        self.assertIn(digest('etag-overlap-v1', '1'), load_guard(self.guard))
        entry, = (await self.request('scan', **self.scope))['etag_holds']
        self.assertNotIn('winner', entry)

    async def test_verified_target_does_not_inherit_foreign_full_hash(self):
        await self.run_pair()
        foreign = fixture.card('1', 'NOTE:First\r\nPHOTO:local\r\n')
        key = digest('google', 'content', foreign.hash)
        keys = load_guard(self.guard)
        self.assertNotIn(key, keys)
        self.guard.write_text(json.dumps(sorted(keys | {key})))
        await self.resolve('winner')
        self.assertEqual(self.b.items['1'][1].hash, foreign.hash)
        await self.check_edits('New')
        await self.b.update('1', foreign, self.b.items['1'][0])
        await self.run_pair()
        self.assertIn(digest('1'), load_guard(self.guard))
        self.assertIn('NOTE:New', self.a.items['1'][1].raw)

    async def test_google_revert_after_icloud_wins(self):
        await self.revert()

    async def test_icloud_revert_after_google_wins_legacy(self):
        await self.revert(reverse=True, legacy=True)

    async def test_same_content_other_uid_remains_held_and_revokes_exception(self):
        original = self.b.items['1'][1]
        await self.resolve('winner')
        self.b.items['2'] = ('"2"', fixture.card('2', 'NOTE:Other\r\nPHOTO:local\r\n'))
        await self.run_pair()
        self.assertNotIn('2', self.a.items)
        self.assertIn(digest('2'), load_guard(self.guard))
        del self.b.items['2']
        await self.b.update('1', original, self.b.items['1'][0])
        await self.run_pair()
        self.assertIn(digest('1'), load_guard(self.guard))
        self.assertIn('NOTE:First', self.a.items['1'][1].raw)

    async def test_moved_href_cannot_reuse_exception(self):
        original = self.b.items['1'][1]
        await self.resolve('winner')
        del self.b.items['1']
        self.b.items['moved'] = ('"3"', original)
        await self.run_pair()
        self.assertIn(digest('1'), load_guard(self.guard))
        self.assertIn('NOTE:First', self.a.items['1'][1].raw)

    async def test_accept_then_real_edit(self):
        before = self.a.items.copy(), self.b.items.copy()
        await self.resolve('accept')
        self.assertEqual(before, (self.a.items, self.b.items))
        await self.a.update('1', fixture.card('1', 'NOTE:Edited\r\n'), '"1"')
        await self.run_pair()
        self.assertIn('NOTE:Edited', self.b.items['1'][1].raw)
        self.assertIn('PHOTO:local', self.b.items['1'][1].raw)

    async def test_mapping_winner_once(self):
        await self.resolve('winner')
        self.assertIn('NOTE:First', self.b.items['1'][1].raw)
