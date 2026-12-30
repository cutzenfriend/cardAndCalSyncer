"""Linked PUTs through the real vdirsyncer CLI, using local books only."""
from contextlib import closing
import sqlite3
import unittest

from vdirsyncer.utils import get_etag_from_file
from vdirsyncer.vobject import Item

import contact_guard
import test_linked_sync as cli


def provider(change):
    return ('-c', f'''
import os, runpy, sys
from vdirsyncer.storage.filesystem import FilesystemStorage
from vdirsyncer.vobject import Item
original = FilesystemStorage.update
async def update(self, href, item, etag):
    {change}
    return await original(self, href, item, etag)
FilesystemStorage.update = update
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
''')


class LinkedFields(unittest.TestCase):
    def setUp(self):
        self.book = cli.LinkedSync()
        self.addCleanup(self.book.doCleanups)
        self.book.setUp()

    def seed(self, apple, google):
        b = self.book
        with closing(sqlite3.connect(b.db)) as db, db:
            for side, path, extra in [('a', b.apple, apple), ('b', b.google, google)]:
                path.write_text(path.read_text().replace('END:VCARD', extra + 'END:VCARD'))
                db.execute(f'UPDATE status SET hash_{side}=?,etag_{side}=?',
                           (Item(path.read_text()).hash, get_etag_from_file(str(path))))

    def test_local_fields_stay_on_each_side(self):
        b = self.book
        apple = 'X-ABME:1\nSOURCE:https://apple.invalid/private\nCLIENTPIDMAP:1;urn:a\n'
        google = 'X-SELF:true\nSOURCE:https://google.invalid/private\nPRODID:Google\n'
        self.seed(apple, google)
        for path, old, new in [(b.apple, 'Original', 'One'), (b.google, 'One', 'Two')]:
            path.write_text(path.read_text().replace('FN:' + old, 'FN:' + new))
            b.sync()
            b.assert_pair(new)
            for card, own, other in [(b.apple, apple, google), (b.google, google, apple)]:
                lines = card.read_text().splitlines()
                self.assertTrue(set(own.splitlines()) <= set(lines))
                self.assertFalse(set(other.splitlines()).intersection(lines))
            before = b.snapshot()
            b.sync()
            self.assertEqual(before, b.snapshot())

    def assert_quarantined(self, change):
        b = self.book
        b.apple.write_text(b.apple.read_text().replace('FN:Original',
                           'FN:New\nNOTE:Important\nTEL;TYPE=HOME:123\nTEL;TYPE=HOME:123'))
        rows = b.rows()
        b.sync(success=False, prefix=provider(change))
        self.assertIn('FN:New', b.google.read_text())
        self.assertEqual(rows, b.rows())
        saved = contact_guard.load_guard(b.guard)
        for kind, ref in b.link.items():
            self.assertIn(contact_guard.digest(ref['uid']), saved)
            self.assertIn(contact_guard.digest(kind, 'href', ref['href']), saved)
        for name in ['New', 'Edited']:
            b.google.write_text(b.google.read_text().replace('FN:New', 'FN:' + name))
            before = b.snapshot()
            self.assertIn('held 1', b.sync())
            self.assertEqual(before, b.snapshot())
            self.assertIn('NOTE:Important', b.apple.read_text())

    def test_lost_note(self):
        self.assert_quarantined(r"item = Item(item.raw.replace('NOTE:Important\r\n', ''))")
        self.assertNotIn('NOTE:', self.book.google.read_text())

    def test_changed_parameter(self):
        self.assert_quarantined("item = Item(item.raw.replace('TYPE=HOME', 'TYPE=WORK'))")

    def test_lost_duplicate(self):
        self.assert_quarantined(r"item = Item(item.raw.replace('TEL;TYPE=HOME:123\r\n', '', 1))")

    def test_weak_readback_etag(self):
        self.assert_quarantined('''await original(self, href, item, etag)
    get = self.get
    async def weak(href):
        card, tag = await get(href)
        return card, 'W/"weak"'
    self.get = weak
    return None''')

    def test_stale_target_before_put(self):
        b = self.book
        b.put(b.apple, 'apple', 'New')
        before = b.snapshot()
        prefix = ('-c', '''
import runpy, sys
from vdirsyncer.sync import Update
from vdirsyncer.storage.filesystem import FilesystemStorage
original = FilesystemStorage.get
run = Update.run
async def changed(self, href):
    item, tag = await original(self, href)
    return item, 'different'
async def race(self, *args):
    FilesystemStorage.get = changed
    return await run(self, *args)
Update.run = race
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
''')
        self.assertIn('changed before update', b.sync(success=False, prefix=prefix))
        self.assertEqual(before, b.snapshot())
        self.assertFalse(b.guard.exists())

    def test_reordering_and_revision_keep_unrelated_hold(self):
        b = self.book
        unrelated = contact_guard.digest('other')
        b.guard.write_text(f'["{unrelated}"]')
        b.put(b.google, 'server', 'Edited')
        b.sync(prefix=provider(r'''item = Item(item.raw.replace('UID:apple\r\n', '').replace(
        'END:VCARD', 'REV:20200101T010000Z\r\nUID:apple\r\nEND:VCARD'))'''))
        b.assert_pair('Edited')
        self.assertEqual(contact_guard.load_guard(b.guard), {unrelated})
        before = b.snapshot()
        b.sync()
        self.assertEqual(before, b.snapshot())

    def test_process_dies_after_put(self):
        self.assert_quarantined('await original(self, href, item, etag); os._exit(9)')

    def test_mixed_local_group_fails_before_put(self):
        b = self.book
        self.seed('item1.TEL:123\n', 'ITEM1.SOURCE:private\nitem1.TEL:456\n')
        b.apple.write_text(b.apple.read_text().replace('Original', 'Edited'))
        before = b.snapshot()
        b.sync(success=False)
        self.assertEqual(before, b.snapshot())
