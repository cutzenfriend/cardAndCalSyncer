import json
import unittest
from contextlib import closing

from contact_guard import digest, load_guard
from test_dup_core import card
import test_uid_links as fixtures


class Review(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.Integration.setUp
    restart = fixtures.Integration.restart
    scan = fixtures.Integration.scan
    request = fixtures.Integration.request
    proposal = fixtures.Integration.proposal

    async def asyncSetUp(self):
        from dup_core import inventory
        rows = await inventory({'icloud': self.a, 'google': self.b})
        self.local.reconcile(dict(before=rows, local=self.local.snapshot(rows),
                                  links_after=[fixtures.link()], targets=[self.local.scope]), rows)
        self.guard = self.local.guard
        self.keys = {digest('i'), digest('g'), digest('icloud', 'href', 'i'),
                     digest('google', 'href', 'g')}
        self.guard.write_text(json.dumps(sorted(self.keys)))

    async def held(self):
        result = await self.request('scan', **self.scope)
        self.assertIn('held_links', result)
        entry, = result['held_links']
        return entry

    async def test_partial_hold_is_not_a_pending_put(self):
        self.guard.write_text(json.dumps([digest('g')]))
        entry = await self.held()
        self.assertFalse(entry['can_release'])
        self.assertTrue(entry['differences'])
        self.assertRegex(entry['id'], '^[a-f0-9]{64}$')
        self.assertEqual((entry['icloud_uid'], entry['google_uid']), ('i', 'g'))

    async def test_changed_card_needs_review(self):
        await self.b.update('g', card('g', 'NOTE:only here\r\n'), self.b['g'][1])
        entry = await self.held()
        self.assertFalse(entry['can_release'])
        self.assertTrue(entry['differences'])
        with self.assertRaises(ValueError):
            await self.request('release_preview', **self.scope, id=entry['id'])

    async def test_unreliable_identity_or_status(self):
        item, tag = self.b['g']
        for bad in ('W/"weak"', '*', '', 'unquoted'):
            self.b['g'] = item, bad
            self.assertFalse((await self.held())['can_release'])
        self.b['g'] = item, tag
        self.a.insert(card('g'))
        self.assertFalse((await self.held())['can_release'])
        del self.a['g']
        with closing(self.local.connect()) as db, db:
            db.execute("INSERT INTO status SELECT 'g','other','other',hash_a,hash_b,etag_a,etag_b FROM status")
        self.assertFalse((await self.held())['can_release'])
        with closing(self.local.connect()) as db, db:
            db.execute('DELETE FROM status')
        self.assertFalse((await self.held())['can_release'])

    async def preview(self):
        entry = await self.held()
        self.assertTrue(entry['can_release'], entry)
        plan = await self.request('release_preview', **self.scope, id=entry['id'])
        self.assertRegex(plan['token'], '^[a-f0-9]{64}$')
        self.assertTrue(plan['summary'] and plan['changes'])
        return dict(self.scope, id=entry['id'], token=plan['token'], confirm=True)

    async def test_matching_edits_after_scan_require_rescan(self):
        entry = await self.held()
        for book, uid in [(self.a, 'i'), (self.b, 'g')]:
            await book.update(uid, card(uid, name='Different Person'), book[uid][1])
        with self.assertRaisesRegex(ValueError, 'Scan again'):
            await self.request('release_preview', **self.scope, id=entry['id'])
        self.assertEqual(load_guard(self.guard), self.keys)
        fresh = await self.held()
        self.assertEqual(fresh['label'], 'Different Person')
        self.assertNotEqual(fresh['id'], entry['id'])
        await self.request('release_preview', **self.scope, id=fresh['id'])

    async def test_preview_with_foreign_hold(self):
        self.assertEqual(await self.scan(), [])
        data = await self.preview()
        self.assertEqual(load_guard(self.guard), self.keys)
        with self.s.db() as db:
            db.execute("INSERT INTO jobs(token,status,payload) VALUES('other','failed',?)",
                       (json.dumps(dict(targets=[self.local.scope])),))
        self.assertFalse((await self.held())['can_release'])
        with self.assertRaises(ValueError):
            await self.request('release_preview', **self.scope, id=data['id'])
        with self.assertRaises(ValueError):
            await self.request('release', **data)

    async def test_release_and_quiet_followup(self):
        from contact_guard import engine, protect
        for book, uid in [(self.a, 'i'), (self.b, 'g')]:
            await book.update(uid, card(uid, name='Changed'), book[uid][1])
        others = {digest('other'), digest('icloud', 'content', self.a['i'][0].hash)}
        self.guard.write_text(json.dumps(sorted(self.keys | others)))
        before = dict(self.a), dict(self.b)
        data = await self.preview()
        for confirm in [False, 'true', 1]:
            with self.assertRaises(ValueError):
                await self.request('release', **dict(data, confirm=confirm))
        result = await self.request('release', **data)
        self.assertTrue(result['summary'])
        self.assertEqual((self.a, self.b), before)
        self.assertEqual(load_guard(self.guard), others)
        self.assertEqual(self.local.links(), [fixtures.link()])
        with closing(engine.SqliteStatus(str(self.path))) as status, protect(self.guard) as held:
            with status.transaction():
                sides = [engine._StorageInfo(book, engine.SubStatus(status, side))
                         for book, side in [(self.a, 'a'), (self.b, 'b')]]
                for side in sides:
                    await side.prepare_new_status()
                    old, new = side.status.get('i'), side.status.get_new('i')
                    self.assertEqual((old.href, old.hash, old.etag), (new.href, new.hash, new.etag))
                self.assertEqual(list(engine._get_actions(*sides)), [])
                self.assertFalse(held)
        self.assertEqual(load_guard(self.guard), others)
        self.assertFalse((await self.request('scan', **self.scope))['held_links'])
        self.guard.write_text(json.dumps(sorted(self.keys | others)))
        with self.assertRaises(ValueError):
            await self.request('release', **data)

    async def test_new_hold_invalidates_other_preview(self):
        first = await self.preview()
        second = await self.preview()
        await self.request('release', **second)
        self.assertFalse(self.guard.exists())
        with self.assertRaisesRegex(ValueError, 'hold changed or missing. Scan again'):
            await self.request('release', **second)
        self.assertFalse(self.guard.exists())
        self.guard.write_text(json.dumps(sorted(self.keys)))
        with self.assertRaises(ValueError):
            await self.request('release', **first)

    async def test_guard_replaced_during_validation(self):
        from unittest.mock import patch
        from dup_local import atomic, validate
        data = await self.preview()

        def race(*args):
            validate(*args)
            atomic(self.guard, self.guard.read_bytes())

        with patch('dup_local.validate', race), self.assertRaises(ValueError):
            await self.request('release', **data)
        self.assertEqual(load_guard(self.guard), self.keys)

    async def test_missing_endpoint(self):
        data = await self.preview()
        self.b.clear()
        with self.assertRaises(ValueError):
            await self.request('release', **data)
        self.assertEqual(load_guard(self.guard), self.keys)
        entry = await self.held()
        self.assertFalse(entry['can_release'])
        self.assertTrue(entry['differences'])

    async def test_expired_preview_cannot_revive(self):
        import time
        from unittest.mock import patch
        data = await self.preview()
        with patch('link_review.time.time', return_value=time.time() + 301), self.assertRaises(ValueError):
            await self.request('release', **data)
        with self.assertRaises(ValueError):
            await self.request('release', **data)
        self.assertEqual(load_guard(self.guard), self.keys)

    async def test_confirmation_rechecks_both_versions_status_and_guard(self):
        data = await self.preview()
        for book, uid in [(self.a, 'i'), (self.b, 'g')]:
            original, tag = book[uid]
            for changed in [(original, '"new"'), (card(uid, 'REV:20200101T010000Z\r\n'), tag)]:
                book[uid] = changed
                with self.assertRaisesRegex(ValueError, 'Scan again'):
                    await self.request('release_preview', **self.scope, id=data['id'])
                with self.assertRaises(ValueError):
                    await self.request('release', **data)
                book[uid] = original, tag
        with closing(self.local.connect()) as db, db:
            db.execute('UPDATE status SET etag_b=?', ('"different"',))
        with self.assertRaises(ValueError):
            await self.request('release', **data)
        fresh = await self.preview()
        self.guard.write_text(json.dumps(sorted(self.keys | {digest('other')})))
        with self.assertRaises(ValueError):
            await self.request('release', **fresh)
        self.assertEqual(load_guard(self.guard), self.keys | {digest('other')})
