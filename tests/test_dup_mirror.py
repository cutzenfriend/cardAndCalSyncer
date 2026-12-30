"""Offline one-way sync using the actual vdirsyncer CLI and persistent status."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from vdirsyncer.sync import SqliteStatus

import confgen
from contact_guard import command
from dup_local import Local


def card(uid, name):
    return f'BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\nEND:VCARD\r\n'


class MirrorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.enterContext(patch.object(confgen, 'STATUS_PATH', str(self.root)))
        self.cfg = dict(accounts={'i': dict(kind='icloud'), 'g': dict(kind='google'),
                                  'r': dict(kind='carddav')}, pairs={
            'main': dict(service='contacts', a='i', b='g', collections=[['contacts', 'src', 'peer']]),
            'copy': dict(service='contacts', a='i', b='r', direction='a_to_b',
                         collections=[['book', 'src', 'dst'], ['other', 'x', 'y']])})
        self.local = Local(self.cfg, ('main', 'contacts'))
        self.local.status.parent.mkdir()
        SqliteStatus(str(self.local.status)).close()
        self.src, self.dst = (self.root / name for name in ('src', 'dst'))
        self.src.mkdir()
        self.dst.mkdir()
        self.cli = [str(Path(sys.executable).with_name('vdirsyncer'))]

    def sync(self, discover=False):
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
        conf = self.root / 'config'
        if discover:
            pair = self.cfg['pairs']['copy']
            conf.write_text(f'[general]\nstatus_path = "{self.root}"\n'
                            f'[pair copy]\na = "{pair["a"]}"\nb = "{pair["b"]}"\n'
                            f'collections = [["book", "{pair["collections"][0][1]}", '
                            f'"{pair["collections"][0][2]}"]]\n'
                            f'conflict_resolution = "{("a" if pair["a"] == "i" else "b")} wins"\n'
                            f'[storage i]\ntype = "filesystem"\npath = "{self.root}"\n'
                            'fileext = ".vcf"\nread_only = true\n'
                            f'[storage r]\ntype = "filesystem"\npath = "{self.root}"\nfileext = ".vcf"\n')
            conf.chmod(0o600)
            self.run_cmd(self.cli, conf, 'discover', env)
        cmd = command(self.cfg, 'copy', 'book', None, env, self.root)
        if discover:
            self.assertIsNone(cmd)
        self.run_cmd(cmd or self.cli, conf, 'sync', env)

    def run_cmd(self, cmd, conf, action, env):
        result = subprocess.run(cmd + ['-c', str(conf), action, 'copy'], env=env,
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def row(self, uid):
        file = self.src / (uid + '.vcf')
        return dict(book='icloud', uid=uid, href=file.name, etag='"1"', raw=file.read_text() if file.exists() else None)

    def payload(self, uids):
        before = [self.row(uid) for uid in uids]
        return dict(before=before, local=self.local.snapshot(before),
                    targets=[['main', 'contacts'], ['copy', 'book']])

    def test_selective_restore_adds_to_existing_hold_in_reverse_mapping(self):
        self.cfg['pairs']['copy'].update(a='r', b='i', collections=[['book', 'dst', 'src', 'b_to_a']])
        for uid in ('removed', 'restored', 'friend'):
            (self.src / (uid + '.vcf')).write_text(card(uid, 'Before'))
        self.sync(discover=True)
        merge = self.payload(['removed'])
        (self.src / 'removed.vcf').unlink()
        self.local.reconcile(merge, [self.row('restored'), self.row('friend')])
        (self.src / 'restored.vcf').unlink()
        restore = dict(self.payload(['restored']), restore_guard=[])
        (self.src / 'restored.vcf').write_text(card('restored', 'From archive'))
        (self.src / 'friend.vcf').write_text(card('friend', 'From archive'))
        rows = [self.row('restored'), self.row('friend')]
        self.local.reconcile(restore, rows)
        self.local.reconcile(restore, rows)  # resumed after local write
        self.sync()
        self.assertIn('Before', (self.dst / 'removed.vcf').read_text())
        self.assertIn('Before', (self.dst / 'restored.vcf').read_text())
        self.assertIn('From archive', (self.dst / 'friend.vcf').read_text())
        self.assertIn('From archive', (self.src / 'restored.vcf').read_text())

    def test_merge_preserves_backup_across_restarts(self):
        copies = [f'copy{i}' for i in range(400)]
        for uid in copies + ['keeper', 'friend', 'gone']:
            (self.src / (uid + '.vcf')).write_text(card(uid, uid))
        self.sync(discover=True)
        protected = copies + ['keeper']
        original = {uid: (self.dst / (uid + '.vcf')).read_bytes() for uid in protected}
        payload = self.payload(protected)
        for uid in copies + ['gone']:
            (self.src / (uid + '.vcf')).unlink()
        (self.src / 'keeper.vcf').write_text(card('keeper', 'Merged'))
        self.local.reconcile(payload, [self.row('keeper'), self.row('friend')])
        for name in ('Edited', 'Another edit'):
            (self.src / 'friend.vcf').write_text(card('friend', name))
            (self.src / 'new.vcf').write_text(card('new', 'New'))
            self.sync()
            self.assertEqual(len(list(self.dst.glob('copy*.vcf'))), len(copies))
            self.assertEqual({uid: (self.dst / (uid + '.vcf')).read_bytes() for uid in protected}, original)
            self.assertIn(name, (self.dst / 'friend.vcf').read_text())
            self.assertTrue((self.dst / 'new.vcf').exists())
            self.assertFalse((self.dst / 'gone.vcf').exists())
            self.assertFalse(list(self.src.glob('copy*.vcf')))
        self.assertIsNone(command(self.cfg, 'copy', 'other', None, {}, self.root))
