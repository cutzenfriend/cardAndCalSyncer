"""Photo policy transitions using real filesystem books and SQLite status."""
import unittest

from contact_guard import digest, load_guard
import test_linked_sync as fixture
import test_photo_sync as photo
from uid_links import write_links


class PhotoMigration(unittest.TestCase):
    put = fixture.LinkedSync.put
    rows = fixture.LinkedSync.rows
    snapshot = fixture.LinkedSync.snapshot
    sync = fixture.LinkedSync.sync
    local = photo.PhotoSync.sync
    edit = photo.PhotoSync.edit

    def setUp(self):
        fixture.LinkedSync.setUp(self)
        write_links(self.guard, [])
        self.put(self.google, 'apple', 'Original')

    def assert_held(self):
        before = self.snapshot()
        for _ in range(2):
            self.assertIn('held', self.local())
            self.assertEqual(self.snapshot(), before)
            self.assertTrue(self.guard.exists())

    def test_rekey_with_two_new_photos_on_first_local_run(self):
        for path in (self.apple, self.google):
            for uid in ('left', 'right'):
                self.edit(path.with_name(uid + '.vcf'), uid, uid, 'PHOTO:a')
        self.sync()
        for source, peer, uid in ((self.apple, self.google, 'left'),
                                  (self.google, self.apple, 'right')):
            source.with_name(uid + '.vcf').unlink()
            self.edit(source.with_name('new-' + uid + '.vcf'), 'new-' + uid, uid, 'PHOTO:c')
            self.edit(peer.with_name(uid + '.vcf'), uid, uid, 'PHOTO:d')
        self.assert_held()

    def check_rekey_with_peer_edit(self, source, peer, field):
        for path in (source, peer):
            self.edit(path.with_name('old.vcf'), 'old', 'Same', 'PHOTO:a')
        self.sync()
        source.with_name('old.vcf').unlink()
        self.edit(source.with_name('new.vcf'), 'new', 'Same', 'PHOTO:c')
        self.edit(peer.with_name('old.vcf'), 'old', 'Same', 'PHOTO:d\n' + field)
        self.assert_held()
        self.assertLessEqual({digest('old'), digest('new')}, load_guard(self.guard))

    def test_migration_rekey_with_peer_note(self):
        self.check_rekey_with_peer_edit(self.apple, self.google, 'NOTE:Peer edit')

    def test_migration_reverse_rekey_with_peer_phone(self):
        self.check_rekey_with_peer_edit(self.google, self.apple, 'TEL:12345')

    def test_existing_uid_takes_missing_cards_photo(self):
        for path in (self.apple, self.google):
            self.edit(path.with_name('old.vcf'), 'old', 'Same', 'PHOTO:a')
            self.edit(path.with_name('existing.vcf'), 'existing', 'Same', 'PHOTO:b')
        self.local()
        self.apple.with_name('old.vcf').unlink()
        self.edit(self.apple.with_name('existing.vcf'), 'existing', 'Same', 'PHOTO:a')
        self.assert_held()

    def check_reencoded_transfer(self, initial):
        expected = set()
        for path in (self.apple, self.google):
            for name in ('left', 'right'):
                for prefix, data in (('old-', 'YWJj'), ('existing-', 'ZGVm')):
                    uid = prefix + name
                    self.edit(path.with_name(uid + '.vcf'), uid, name, 'PHOTO;ENCODING=b:' + data)
                    expected.add(digest(uid))
        initial()
        for source, name in ((self.apple, 'left'), (self.google, 'right')):
            source.with_name('old-' + name + '.vcf').unlink()
            uid = 'existing-' + name
            self.edit(source.with_name(uid + '.vcf'), uid, name, 'PHOTO;ENCODING=B:YWJj')
        self.assert_held()
        self.assertLessEqual(expected, load_guard(self.guard))

    def test_reencoded_transfer_local(self):
        self.check_reencoded_transfer(self.local)

    def test_reencoded_transfer_migration(self):
        self.check_reencoded_transfer(self.sync)

    def test_unchanged_duplicate_does_not_block_deletion(self):
        for path in (self.apple, self.google):
            for uid, data in (('old', 'YWJj'), ('existing', 'ZGVm')):
                self.edit(path.with_name(uid + '.vcf'), uid, 'Same', 'PHOTO;ENCODING=b:' + data)
        self.local()
        self.apple.with_name('old.vcf').unlink()
        rows, cards = self.snapshot()
        del cards[self.google.with_name('old.vcf')]
        for _ in range(2):
            self.local()
            self.assertFalse(self.guard.exists())
            self.assertEqual(self.snapshot(), ([row for row in rows if row[0] != 'old'], cards))

    def test_migrate_stale_update_hash_in_either_direction(self):
        from vdirsyncer.vobject import Item
        self.sync()
        for path, name in ((self.apple, 'Updated'), (self.google, 'Again')):
            self.put(path, 'apple', name)
            self.sync()
            self.assertNotEqual(*self.rows()[0][-2:])
            value = Item(path.read_text()).hash
            before = self.snapshot()[1]
            for _ in range(2):
                self.local()
                self.assertEqual(self.rows()[0][-2:], (value, value))
                self.assertEqual(self.snapshot()[1], before)

    def test_stale_update_with_changed_peer_is_not_proof(self):
        self.sync()
        self.put(self.apple, 'apple', 'Updated')
        self.sync()
        self.edit(self.apple, 'apple', 'Updated', 'PHOTO:x')
        before = self.snapshot()
        self.assertIn('without a new ETag', self.local())
        self.assertIn(digest('apple'), load_guard(self.guard))
        self.assertEqual(self.snapshot(), before)
