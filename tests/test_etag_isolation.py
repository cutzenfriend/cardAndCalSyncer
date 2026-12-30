import json
import sqlite3
import unittest
from contextlib import closing

from contact_guard import digest, load_guard
import test_photo_migration as fixture


class Isolation(unittest.TestCase):
    setUp = fixture.PhotoMigration.setUp
    sync = fixture.PhotoMigration.sync
    local = fixture.PhotoMigration.local
    edit = fixture.PhotoMigration.edit
    put = fixture.PhotoMigration.put
    rows = fixture.PhotoMigration.rows
    snapshot = fixture.PhotoMigration.snapshot

    def test_marker_alone_blocks_update_and_deletion_after_restart(self):
        for path in (self.apple, self.google):
            self.put(path.with_name('peer.vcf'), 'peer', 'Peer')
        self.local()
        original = self.rows()[0]
        marker = digest('etag-v1', 'google', 'apple')
        for missing in (False, True):
            self.guard.write_text(json.dumps([marker]))
            if missing:
                self.google.unlink()
                self.put(self.apple, 'apple', 'Original')
            else:
                self.put(self.apple, 'apple', 'Held')
            name = 'Second' if missing else 'First'
            self.put(self.apple.with_name('peer.vcf'), 'peer', name)
            before = self.snapshot()[1]
            log = self.local()
            self.assertIn('FN:' + name, self.google.with_name('peer.vcf').read_text())
            for path in (self.apple, self.google):
                self.assertEqual(self.snapshot()[1].get(path), before.get(path))
            self.assertEqual(self.rows()[0], original)
            self.assertIn('Contact ETag hold', log)
            self.assertIn(marker, load_guard(self.guard))

    def test_marker_on_native_google_uid_survives_link_translation(self):
        from uid_links import write_links
        self.guard.write_text(json.dumps([digest('etag-v1', 'google', 'server')]))
        self.put(self.google, 'server', 'Original')
        write_links(self.guard, [self.link])
        self.put(self.apple, 'apple', 'Held')
        before = self.snapshot()
        self.sync()
        self.assertEqual(self.snapshot(), before)

    def stale(self, column):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('UPDATE status SET hash_' + column + "=? WHERE ident='apple'", ('a'*64,))

    def test_equivalent_shared_data_refreshes_only_local_hash(self):
        self.sync()
        self.edit(self.apple, 'apple', 'Original', 'PHOTO:a\nTEL;TYPE=CELL,VOICE:+49 151 000 0000')
        self.edit(self.google, 'apple', 'Original', 'PHOTO:b\nTEL;TYPE=CELL:+49 151 000 0000')
        from vdirsyncer.utils import get_etag_from_file
        from vdirsyncer.vobject import Item
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('UPDATE status SET etag_a=?, etag_b=?, hash_a=?',
                       (get_etag_from_file(str(self.apple)), get_etag_from_file(str(self.google)),
                        Item(self.apple.read_text()).hash))
        self.stale('b')
        before = self.snapshot()[1]
        for _ in range(2):
            self.assertNotIn('Copying', self.local())
            self.assertFalse(self.guard.exists())
            self.assertEqual(self.snapshot()[1], before)
            self.assertEqual(self.rows()[0][-1], Item(self.google.read_text()).hash)
        self.edit(self.google, 'apple', 'After', 'PHOTO:b\nTEL;TYPE=CELL:+49 151 000 0000')
        self.local()
        self.assertIn('FN:After', self.apple.read_text())
        self.assertIn('PHOTO:a', self.apple.read_text())
        self.assertNotIn('Copying', self.local())

    def test_isolate_silent_change_and_commit_other_updates(self):
        for path in (self.apple, self.google):
            self.put(path.with_name('peer.vcf'), 'peer', 'Peer')
        self.sync()
        self.edit(self.google, 'apple', 'Original', 'NOTE:Private')
        # Simulate the cached ETag already pointing at a different representation.
        from vdirsyncer.utils import get_etag_from_file
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE status SET etag_b=? WHERE ident='apple'", (get_etag_from_file(str(self.google)),))
        self.put(self.apple.with_name('peer.vcf'), 'peer', 'Changed')
        before = self.snapshot()
        log = self.local()
        self.assertIn('ETag', log)
        self.assertNotIn('Private', log)
        self.assertIn(digest('etag-v1', 'google', 'apple'), load_guard(self.guard))
        self.assertIn('FN:Changed', self.google.with_name('peer.vcf').read_text())
        self.assertEqual(self.rows()[0], before[0][0])
        for p in (self.apple, self.google):
            self.assertEqual(self.snapshot()[1][p], before[1][p])
        self.put(self.apple, 'apple', 'Later')
        self.put(self.google, 'apple', 'Changed again')
        stable = self.snapshot()
        self.assertIn('Contact ETag hold', self.local())
        self.assertEqual(stable, self.snapshot())
