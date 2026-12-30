import json
import unittest
from types import SimpleNamespace

import contact_guard
import test_dup_core
from db import Database
from runner import Runner


class ProbeGuard(unittest.IsolatedAsyncioTestCase):
    restart = test_dup_core.TestService.restart

    def setUp(self):
        test_dup_core.TestService.setUp(self)
        self.cfg['accounts']['r'] = {}
        self.cfg['pairs']['copy'] = dict(service='contacts', direction='a_to_b', a='i', b='r',
                                         collections=[['backup','a','dest']])
        self.runner = Runner(Database(str(self.root / 'db')), SimpleNamespace(get=lambda: self.cfg))
        self.addCleanup(self.runner.db._conn.close)
        self.calls = []
        self.b.clear()

        async def upload(item):
            self.calls.append(item.uid)
            if len(self.calls) == self.guard_after:
                self.created_guard = self.guard('copy')
            self.b.insert(item)
            return item.uid, '"1"'

        self.guard_after = None
        self.b.upload = upload

    def guard(self, pid):
        p = self.cfg['pairs'][pid]
        path = contact_guard.guard_path(self.status, pid, p, p['collections'][0])
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps([contact_guard.digest('1')]))
        return path

    async def test_saved_guard_on_mapping_or_linked_mirror_prevents_all_probes(self):
        for pid in ('p', 'copy'):
            with self.subTest(pid=pid):
                path = self.guard(pid)
                result = await self.runner.diagnose('p', 'c')
                path.unlink()
                self.assertEqual(self.calls, [])
                self.assertEqual(result['status'], 'failed')
                self.assertIn('guard', result['reason'])

    async def test_guard_rechecked_before_fresh_uid_and_control(self):
        for count in (1, 2):
            with self.subTest(count=count):
                self.calls.clear()
                self.guard_after = count
                result = await self.runner.diagnose('p', 'c')
                self.created_guard.unlink()
                self.assertEqual(len(self.calls), count)
                self.assertEqual(result['status'], 'failed')
                self.assertIn('guard', result['reason'])
