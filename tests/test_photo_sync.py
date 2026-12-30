"""Offline photo policy through the actual guarded vdirsyncer CLI."""
import os
import unittest
from unittest.mock import patch

import test_linked_sync as fixture
from uid_links import write_links


class PhotoSync(unittest.TestCase):
    setUp = fixture.LinkedSync.setUp
    put = fixture.LinkedSync.put
    rows = fixture.LinkedSync.rows
    snapshot = fixture.LinkedSync.snapshot

    def sync(self, **kwargs):
        with patch.dict(os.environ, CACS_GUARD_PHOTO_POLICY='local'):
            return fixture.LinkedSync.sync(self, **kwargs)

    def edit(self, path, uid, name, photo):
        self.put(path, uid, name)
        path.write_text(path.read_text().replace('END:VCARD', photo + '\nEND:VCARD'))

    def test_upload_without_links(self):
        write_links(self.guard, [])
        self.put(self.google, 'apple', 'Original')
        for path, uid in [(self.apple, 'left'), (self.google, 'right')]:
            self.edit(path.with_name(uid + '.vcf'), uid, uid, 'pHoTo;ENCODING=b:YW\n Jj')
        self.sync()
        for path, uid in [(self.google, 'left'), (self.apple, 'right')]:
            self.assertNotIn('PHOTO', path.with_name(uid + '.vcf').read_text().upper())
        before = self.snapshot()
        self.sync()
        self.assertEqual(self.snapshot(), before)
    def test_real_edit_beats_local_photo_change_and_round_trips(self):
        self.edit(self.apple, 'apple', 'Edit', 'PHOTO:a')
        self.edit(self.google, 'server', 'Original', 'PHOTO:b')
        self.sync()
        fixture.LinkedSync.assert_pair(self, 'Edit')
        self.assertIn('PHOTO:b', self.google.read_text())
        self.edit(self.google, 'server', 'Back', 'PHOTO:c')
        self.sync()
        fixture.LinkedSync.assert_pair(self, 'Back')
        self.assertIn('PHOTO:a', self.apple.read_text())
        self.edit(self.google, 'server', 'Back', 'PHOTO:d')
        before = self.snapshot()[1]
        self.sync()
        self.assertEqual(self.snapshot()[1], before)
        self.assertNotIn('Copying', self.sync())
    def test_unlinked_update_preserves_fresh_target_and_uid_guard(self):
        write_links(self.guard, [])
        self.edit(self.google, 'apple', 'Original', 'PHOTO:b')
        self.edit(self.apple, 'apple', 'Edit', 'PHOTO:a')
        self.sync()
        self.assertIn('PHOTO:b', self.google.read_text())
        self.assertIn('FN:Edit', self.google.read_text())
        self.edit(self.google, 'apple', 'Back', 'PHOTO:c')
        self.sync()
        self.assertIn('PHOTO:a', self.apple.read_text())
        self.assertIn('FN:Back', self.apple.read_text())
        before = self.snapshot()
        self.sync()
        self.assertEqual(self.snapshot(), before)
        self.edit(self.apple, 'replacement', 'Back', 'PHOTO:a')
        before = self.snapshot()
        self.assertIn('held', self.sync())
        self.assertEqual(self.snapshot(), before)
    def test_mixed_group_stops_before_upload(self):
        self.edit(self.apple.with_name('new.vcf'), 'new', 'New',
                  'item1.PHOTO:x\nITEM1.X-ABLabel:Home')
        before = self.snapshot()
        self.sync(success=False)
        self.assertEqual(self.snapshot(), before)
    def test_command_selects_pair_policy_without_masking_sync_log(self):
        import contact_guard
        from sync_attempts import sanitize
        from unittest.mock import Mock
        p = dict(a='a', b='b', service='contacts', collections=[['book', 'x', 'y']],
                 photo_policy='local')
        cfg = dict(pairs={'p': p}, accounts=dict(a=dict(kind='icloud'), b=dict(kind='google')))
        db = Mock()
        db.contact_creations.return_value = []
        env = {}
        contact_guard.command(cfg, 'p', 'book', db, env, self.root)
        self.assertEqual(env.get('CACS_GUARD_PHOTO_POLICY'), 'local')
        self.assertEqual(sanitize('Syncing local/book', env), 'Syncing local/book')
        p['photo_policy'] = 'bad'
        with self.assertRaises(ValueError):
            contact_guard.command(cfg, 'p', 'book', db, {}, self.root)
    def test_existing_different_photos_do_not_trigger_initial_conflict(self):
        for path, photo in ((self.apple, 'PHOTO:x'), (self.google, 'PHOTO:y')):
            self.edit(path.with_name('peer.vcf'), 'peer', 'Peer', photo)
        before = self.snapshot()[1]
        self.sync()
        self.assertEqual(self.snapshot()[1], before)
    def test_legacy_photo_conflict_cannot_silently_discard_edit(self):
        import test_linked_fields
        self.book = self
        test_linked_fields.LinkedFields.seed(self, 'PHOTO:x\n', 'PHOTO:x\n')
        self.edit(self.apple, 'apple', 'Edit', 'PHOTO:x')
        self.edit(self.google, 'server', 'Original', 'PHOTO:y')
        before = self.snapshot()
        self.sync(success=False)
        self.assertEqual(self.snapshot(), before)
    def test_uid_replacement_with_new_href_and_changed_photo_is_held(self):
        write_links(self.guard, [])
        self.edit(self.apple, 'apple', 'Original', 'PHOTO:a')
        self.edit(self.google, 'apple', 'Original', 'PHOTO:b')
        self.sync()
        self.apple.unlink()
        self.edit(self.apple.with_name('new.vcf'), 'new', 'Original', 'PHOTO:c')
        before = self.snapshot()
        self.assertIn('held', self.sync())
        self.assertEqual(self.snapshot(), before)
    def test_unlinked_unchanged_etag_cannot_hide_edit(self):
        write_links(self.guard, [])
        self.put(self.google, 'apple', 'Original')
        self.sync()
        old = self.google.stat()
        self.edit(self.google, 'apple', 'Unsynced', 'PHOTO:b')
        os.utime(self.google, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.put(self.apple, 'apple', 'Concurrent')
        before = self.snapshot()
        self.assertIn('ETag hold', self.sync())
        self.assertTrue(self.guard.exists())
        self.assertEqual(self.snapshot(), before)
    def test_uploaded_baseline_handles_concurrent_real_edits(self):
        left, right = (p.with_name('peer.vcf') for p in (self.apple, self.google))
        self.edit(left, 'peer', 'Start', 'PHOTO:a')
        self.sync()
        self.edit(left, 'peer', 'A', 'PHOTO:a')
        self.edit(right, 'peer', 'B', 'PHOTO:b')
        self.sync()
        self.assertIn('FN:B', left.read_text())
        self.assertIn('PHOTO:a', left.read_text())
    def test_projection_cache_drops_obsolete_contact_fingerprints(self):
        import sqlite3
        from contextlib import closing
        self.edit(self.apple, 'apple', 'Original', 'PHOTO:a')
        self.sync()
        self.edit(self.apple, 'apple', 'Original', 'PHOTO:b')
        self.sync()
        self.sync()
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM photo_projection').fetchone()[0], 2)
