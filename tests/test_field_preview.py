import json
import unittest

import test_dup_core as fixtures
from test_dup_core import card


class FieldPreview(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.TestService.setUp
    restart = fixtures.TestService.restart
    scan = fixtures.TestService.scan
    request = fixtures.TestService.request
    preview = fixtures.TestService.preview

    async def test_merge_and_restore_show_only_changed_values_per_card(self):
        self.a.insert(card('1', 'NOTE:Lunch at noon\r\n', name='Samuel'))
        self.b.insert(card('1', 'TITLE:Manager\r\n'))
        self.a.insert(card('2'))
        with self.assertNoLogs('dup_state', level='DEBUG'):
            plan = await self.preview(FN='Samuel')
        apple, google = (next(s for s in plan['changes'] if book in s and s.startswith('Merge'))
                         for book in ('icloud', 'google'))
        self.assertIn('TITLE: Manager', apple)
        self.assertNotIn('Lunch at noon', apple)
        self.assertIn('NOTE: Lunch at noon', google)
        self.assertIn('FN: Samuel', google)
        self.assertIn('remove: FN: Sam', google)
        self.assertNotIn('TITLE', google)
        self.assertNotIn('a@example.com', str(plan))
        await self.request('apply', token=plan['token'])
        undo = await self.request('restore_preview', token=plan['token'], ids=[])
        change = next(s for s in undo['changes'] if 'google' in s)
        self.assertIn('add: FN: Sam', change)
        self.assertIn('remove: FN: Samuel', change)
        self.assertIn('NOTE: Lunch at noon', change)

    async def test_binary_and_data_uris_stay_hidden(self):
        self.a.insert(card('2', 'PHOTO;ENCODING=b:SECRET1\r\nKEY:SECRET2\r\n'
                                'X-ATTACH;VALUE=binary:SECRET3\r\n'
                                'X-CUSTOM;encoding="BASE64":SECRET4\r\n'
                                'URL:data:image/png;base64,SECRET5\r\n'
                                'NOTE:' + 'SECRET6'*200 + '\r\n'))
        changes = ' '.join((await self.preview())['changes'])
        self.assertNotIn('SECRET', changes)
        for field in ('PHOTO', 'KEY', 'X-ATTACH', 'X-CUSTOM', 'URL', 'NOTE'):
            self.assertIn(field, changes)

    async def test_contact_methods_keep_types_and_matching_labels(self):
        self.a.insert(card('2', 'item1.EMAIL;TYPE=HOME;TYPE=INTERNET:other@example.org\r\n'
                                'item2.TEL;type="WORK,VOICE";LABEL="Desk: 1":tel:+49-123-45678\r\n'
                                'item2.X-ABLabel:Office\r\nitem1.X-ABLabel:Personal\r\n'))
        first = (await self.preview())['changes'][0]
        self.assertIn('EMAIL;TYPE=HOME;TYPE=INTERNET: other@example.org (Personal)', first)
        self.assertIn('TEL;type="WORK,VOICE";LABEL="Desk: 1": tel:+49-123-45678 (Office)', first)

    async def test_v014_preview_requires_rescan(self):
        self.a.insert(card('2'))
        token = (await self.preview())['token']
        payload = json.loads(self.s.job(token)['payload'])
        payload['preview_version'] = 1
        with self.s.db() as db:
            db.execute('UPDATE jobs SET payload=? WHERE token=?', (json.dumps(payload), token))
        with self.assertRaisesRegex(ValueError, 'Preview expired'):
            await self.request('apply', token=token)
        self.assertIn('2', self.a)

    async def test_old_preview_requires_fresh_consent_but_old_jobs_resume(self):
        self.a.insert(card('2', 'NOTE:remember\r\n'))
        token = (await self.preview())['token']
        payload = json.loads(self.s.job(token)['payload'])
        payload.pop('preview_version', None)  # v0.1.3 had no version marker
        with self.s.db() as db:
            db.execute('UPDATE jobs SET payload=? WHERE token=?', (json.dumps(payload), token))
        self.restart()
        with self.assertRaisesRegex(ValueError, 'Preview expired'):
            await self.request('apply', token=token)
        self.assertIn('2', self.a)
        self.assertFalse(self.s.blocked('p'))
        # Simulate the old release already having archived the same operation.
        self.s.archive(self.s.job(token), payload)
        self.restart()
        self.assertTrue(self.s.blocked('p'))
        await self.request('resume', token=token)
        self.assertNotIn('2', self.a)
        self.assertFalse(self.s.blocked('p'))

    async def test_binary_name_not_repeated_in_deleted_card_heading(self):
        item = card('2')
        self.a.insert(fixtures.Item(item.raw.replace('FN:Sam', 'FN;ENCODING=b:SECRET')))
        plan = await self.preview(FN='Sam')
        self.assertNotIn('SECRET', str(plan))
