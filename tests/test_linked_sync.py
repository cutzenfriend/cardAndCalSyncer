"""Exercise the guarded CLI against two local vdirsyncer filesystem books."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from vdirsyncer.sync import SqliteStatus
from vdirsyncer.utils import get_etag_from_file
from vdirsyncer.vobject import Item

import contact_guard
from uid_links import write_links


class LinkedSync(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        self.guard = root / 'guard.json'
        self.apple = root / 'aa/book/first.vcf'
        self.google = root / 'bb/book/second.vcf'
        self.conf = root / 'config'
        self.conf.write_text(f'[general]\nstatus_path = "{root}/status"\n'
                             '[pair p]\na = "aa"\nb = "bb"\ncollections = ["book"]\n'
                             'conflict_resolution = "b wins"\n' + ''.join(
                                 f'[storage {s}]\ntype = "filesystem"\npath = "{root}/{s}"\nfileext = ".vcf"\n'
                                 for s in ('aa', 'bb')))
        self.conf.chmod(0o600)
        self.kinds = ['icloud', 'google']
        self.link = {}
        seed = []
        for kind, path, uid in zip(self.kinds, (self.apple, self.google), ('apple', 'server')):
            path.parent.mkdir(parents=True)
            self.put(path, uid, 'Original')
            self.link[kind] = dict(uid=uid, href=path.name)
            seed.append(dict(href=path.name, hash=Item(path.read_text()).hash,
                             etag=get_etag_from_file(str(path))))
        write_links(self.guard, [self.link])
        subprocess.run([str(Path(sys.executable).with_name('vdirsyncer')), '-c', str(self.conf),
                        'discover', 'p'], check=True, capture_output=True, timeout=20)
        self.db = root / 'status/p/book.items'
        self.db.parent.mkdir(exist_ok=True)
        status = SqliteStatus(str(self.db))
        try:
            status.load_legacy_status({'apple': seed})
        finally:
            status.close()

    def put(self, path, uid, name):
        path.write_text(f'BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\nEND:VCARD\r\n')

    def sync(self, success=True, mirror=False, prefix=()):
        env = dict(os.environ, CACS_GUARD_PATH=str(self.guard), CACS_GUARD_RECENT='[]',
                   CACS_GUARD_KINDS=json.dumps(self.kinds), CACS_GUARD_MIRROR='1' if mirror else '0')
        result = subprocess.run([sys.executable, '-B', *prefix, contact_guard.__file__, '-c', str(self.conf),
                                 'sync', 'p'], env=env, capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode == 0, success, result.stderr)
        return result.stderr

    def assert_pair(self, name):
        for path, uid in ((self.apple, 'apple'), (self.google, 'server')):
            self.assertEqual(list(path.parent.glob('*.vcf')), [path])
            self.assertEqual(Item(path.read_text()).uid, uid)
            self.assertIn('FN:' + name, path.read_text().splitlines())

    def test_google_edit(self):
        self.put(self.google, 'server', 'From Google')
        self.sync()
        self.assert_pair('From Google')

    def rows(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            return db.execute('SELECT ident,href_a,href_b,hash_a,hash_b FROM status ORDER BY ident').fetchall()

    def test_round_trip_and_conflict(self):
        for path, uid, name in [(self.apple, 'apple', 'Edit'), (self.google, 'server', 'Original'),
                                (self.google, 'server', 'Winner')]:
            if name == 'Winner':
                self.put(self.apple, 'apple', 'Loser')
            self.put(path, uid, name)
            self.sync()
            self.assert_pair(name)
            value = Item(path.read_text()).hash
            self.assertEqual(self.rows(), [('apple', 'first.vcf', 'second.vcf', value, value)])
        self.sync()
        self.assert_pair('Winner')

    def snapshot(self):
        return self.rows(), {p: (p.stat().st_mtime_ns, p.read_bytes())
                             for p in self.root.glob('*/book/*.vcf')}

    def assert_blocked(self):
        self.put(self.apple.parent / 'peer.vcf', 'peer', 'Independent')
        before = self.snapshot()
        self.sync(success=False)
        self.assertEqual(self.snapshot(), before)

    def test_missing_status(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DELETE FROM status')
        self.assert_blocked()

    def test_missing_endpoint(self):
        self.put(self.google.parent / 'other.vcf', 'other', 'Friend')
        self.google.unlink()
        self.assert_blocked()

    def test_reserved_uid_collision(self):
        self.put(self.apple.parent / 'wrong.vcf', 'server', 'Not the linked contact')
        self.assert_blocked()

    def test_replaced_with_same_etag(self):
        old = self.google.stat()
        self.put(self.google, 'stolen', 'Original')
        os.utime(self.google, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.put(self.apple, 'apple', 'New edit')
        self.assert_blocked()

    def test_restore_guard_on_either_endpoint(self):
        self.put(self.apple, 'apple', 'Held')
        for kind, endpoint in self.link.items():
            for key in (contact_guard.digest(endpoint['uid']),
                        contact_guard.digest(kind, 'href', endpoint['href'])):
                with self.subTest(kind=kind, key=key):
                    self.guard.write_text(json.dumps([key]))
                    before = self.snapshot()
                    self.assertIn('held 1', self.sync())
                    self.assertEqual(self.snapshot(), before)

    def test_multiple_uid_properties(self):
        self.put(self.google, 'server', 'Edit')
        self.google.write_text(self.google.read_text().replace('FN:', 'UID:another\nFN:'))
        self.assert_blocked()

    def test_swapped_binding(self):
        self.put(self.google, 'apple', 'Wrong')
        self.put(self.apple, 'server', 'Wrong')
        self.assert_blocked()

    def test_moved_resource(self):
        self.apple.rename(self.apple.with_name('moved.vcf'))
        self.assert_blocked()

    def test_reversed_accounts_and_a_wins(self):
        self.kinds.reverse()
        self.apple, self.google = self.google, self.apple
        self.link['icloud']['href'], self.link['google']['href'] = self.apple.name, self.google.name
        write_links(self.guard, [self.link])
        self.conf.write_text(self.conf.read_text().replace('b wins', 'a wins'))
        self.put(self.google, 'server', 'Google wins')
        self.put(self.apple, 'apple', 'Other')
        self.sync()
        self.assert_pair('Google wins')

    def test_mirror_keeps_physical_identities(self):
        self.guard.write_text(json.dumps([contact_guard.digest(uid) for uid in ('apple', 'server')]))
        self.put(self.google, 'server', 'Edit')
        before = self.snapshot()
        self.assertIn('held 2', self.sync(mirror=True))
        self.assertEqual(self.snapshot(), before)

    def test_conflicting_status_binding(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("UPDATE status SET href_b='retired.vcf'")
        self.assert_blocked()

    def test_reused_etag_with_different_content(self):
        old = self.google.stat()
        self.put(self.google, 'server', 'Replaced')
        os.utime(self.google, ns=(old.st_atime_ns, old.st_mtime_ns))
        self.put(self.apple, 'apple', 'New edit')
        self.assert_blocked()

    def test_uid_rewritten_during_put(self):
        # Simulate provider behaviour below the real CLI and action planner.
        prefix = ('-c', """
import runpy, sys
from vdirsyncer.storage.filesystem import FilesystemStorage
original = FilesystemStorage.update
async def rewrite(self, href, item, etag):
    return await original(self, href, item.with_uid('unexpected'), etag)
FilesystemStorage.update = rewrite
sys.argv.pop(0)
runpy.run_path(sys.argv[0], run_name='__main__')
""")
        self.put(self.apple, 'apple', 'Edit')
        before = self.rows()
        self.sync(success=False, prefix=prefix)
        self.assertEqual(Item(self.google.read_text()).uid, 'unexpected')
        self.assertEqual(self.rows(), before)
        self.assert_blocked()

    def test_multiple_links_and_unrelated_upload(self):
        second = {'icloud': dict(uid='left', href='left.vcf'),
                  'google': dict(uid='right', href='right.vcf')}
        write_links(self.guard, [self.link, second])
        left = self.apple.with_name('left.vcf')
        right = self.google.with_name('right.vcf')
        self.put(left, 'left', 'Second')
        self.put(right, 'right', 'Second')
        value = Item(left.read_text()).hash
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('INSERT INTO status VALUES (?,?,?,?,?,?,?)',
                       ('left', left.name, right.name, value, value,
                        get_etag_from_file(str(left)), get_etag_from_file(str(right))))
        self.put(left, 'left', 'Two')
        self.put(self.apple, 'apple', 'One')
        self.put(self.google.with_name('friend.vcf'), 'friend', 'Friend')
        self.assertIn('uploading) item friend to aa/book', self.sync())
        self.assertEqual(Item(right.read_text()).uid, 'right')
        self.assertIn('FN:Two', right.read_text())
        self.assertIn('FN:One', self.google.read_text())
        self.assertEqual({row[0] for row in self.rows()}, {'apple', 'left', 'friend'})
        before = self.snapshot()
        self.sync()
        self.assertEqual(self.snapshot(), before)
