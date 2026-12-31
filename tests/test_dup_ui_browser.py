"""Offline Chromium contract tests. Install Playwright and its Chromium browser."""
import unittest
from pathlib import Path
from urllib.parse import urlsplit

from jinja2 import Environment, FileSystemLoader

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

APP = Path(__file__).resolve().parents[1] / 'app'
SCOPE = dict(pair='p', collection='friends')


@unittest.skipUnless(sync_playwright, 'optional Playwright browser tests')
class DuplicateBrowser(unittest.TestCase):
    def setUp(self):
        pw = sync_playwright().start()
        self.addCleanup(pw.stop)
        browser = pw.chromium.launch()
        self.addCleanup(browser.close)
        self.page = browser.new_page(service_workers='block')
        self.page.set_default_timeout(5000)
        self.calls, self.errors = [], []
        self.page.on('pageerror', lambda e: self.errors.append(str(e)))
        cards = [dict(id=str(i), book=book, label='Contact ' + str(i),
                      protected=False, recommended=i != 1, fields={'NOTE': ['<img onerror=alert()>']})
                 for i, book in enumerate(['Alpha', 'Alpha', 'Beta'])]
        groups = [dict(id=str(i), label=f'Group {i}', confidence='high', cards=cards,
                       conflicts={'FN': ['Alice', 'Ali']}) for i in range(400)]
        self.responses = dict(scan=dict(groups=groups, backups=['Radicale']),
                              history=dict(days=30, items=[]),
                              preview=dict(token='plan', summary='Merge contacts', changes=['Remove copy']))
        env = Environment(loader=FileSystemLoader(APP / 'templates'), autoescape=True)
        self.html = env.get_template('duplicates.html').render(app_name='Test', books=[dict(**SCOPE, label='Friends')])
        self.page.route('**/*', self.respond)
        self.page.goto('http://testserver/duplicates')
        self.assertTrue(self.page.locator('nav a[href="/duplicates"].active').is_visible())

    def respond(self, route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != 'testserver':
            return route.abort()
        if url.path == '/duplicates':
            return route.fulfill(content_type='text/html', body=self.html)
        if url.path.startswith('/static/'):
            return route.fulfill(path=APP / url.path[1:])
        if url.path.startswith('/api/duplicates/'):
            action = url.path.split('/')[-1]
            self.calls.append((action, req.post_data_json))
            response = self.responses.get(action, {'message': 'Completed'})
            return route.fulfill(json=response, status=409 if 'detail' in response else 200)
        return route.fulfill(json={})

    def tearDown(self):
        self.assertEqual(self.errors, [])

    def button(self, name):
        return self.page.get_by_role('button', name=name, exact=True)

    def test_read_only_etag_holds(self):
        scan = self.responses['scan']
        scan.update(groups=[], etag_holds=[
            dict(book='icloud', uid='u<em>', label='Sam <img>', differences=['TEL: count changed']),
            dict(book='google', uid='g', label='Pat', differences=[])])
        self.button('Scan').click()
        self.page.get_by_text('No duplicates found.').wait_for()
        panel = self.page.locator('#etag-holds')
        self.assertTrue(panel.is_visible())
        for text in ('Sam <img>', 'iCloud', 'UID: u<em>', 'TEL: count changed',
                     'Google', 'Pat', 'No current field differences'):
            self.assertIn(text, panel.inner_text())
        self.assertEqual(panel.locator('img, em, button, a').count(), 0)
        self.assertFalse(self.page.locator('#held-links').is_visible())
        scan['etag_holds'] = []
        self.button('Scan').click()
        panel.wait_for(state='hidden')
        self.assertNotIn('Sam', panel.text_content())

    def scan_etag(self, **options):
        hold = dict(book='icloud', uid='u1', label='Sam <img>', differences=['TEL changed'],
                    id='a'*64, winner='google', can_resolve=True, can_accept=False)
        hold.update(options)
        self.responses['scan'].update(groups=[], etag_holds=[hold, dict(hold, id='b'*64, can_resolve=False, can_accept=False)])
        self.responses['etag_preview'] = dict(token='c'*64, summary='Review <img>', changes=['TEL <em>'])
        self.button('Scan').click()
        self.page.get_by_text('No duplicates found.').wait_for()

    def test_etag_priority(self):
        self.scan_etag()
        self.assertEqual(self.page.locator('#etag-list button').count(), 1)
        preview = self.button('Preview Google priority')
        preview.click()
        dialog = self.page.locator('#plan')
        dialog.wait_for()
        target = dict(**SCOPE, id='a'*64, mode='winner')
        self.assertEqual(self.calls[-1], ('etag_preview', target))
        for text in ('Sam <img>', 'u1', 'Review <img>', 'TEL <em>', 'Google', 'iCloud', 'lost'):
            self.assertIn(text, dialog.inner_text())
        self.assertEqual(dialog.locator('img, em').count(), 0)
        self.button('Cancel').click()
        self.assertNotIn('etag_resolve', dict(self.calls))
        self.responses['etag_preview']['token'] = 'd'*64
        preview.click()
        self.responses['scan']['etag_holds'] = []
        self.button('Confirm priority').click()
        self.page.get_by_text('No duplicates found.').wait_for()
        self.assertEqual(self.calls[-2:], [('etag_resolve', dict(**target, token='d'*64, confirm=True)),
                                           ('scan', SCOPE)])
        self.assertFalse(self.page.locator('#etag-holds').is_visible())

    def test_etag_legacy(self):
        self.scan_etag(can_accept=True, legacy=True)
        for attempt in range(2):
            self.button('Preview local acceptance').click()
            dialog = self.page.locator('#plan')
            dialog.wait_for()
            confirm = self.button('Confirm local acceptance')
            self.assertTrue(confirm.is_disabled())
            self.assertIn('older UID hold', dialog.inner_text())
            dialog.get_by_role('checkbox').check()
            if not attempt:
                self.button('Cancel').click()
        confirm.click()
        self.page.get_by_text('No duplicates found.').wait_for()
        self.assertEqual(self.calls[-2][0], 'etag_resolve')
        self.assertIs(self.calls[-2][1]['confirm_legacy'], True)

    def test_etag_accept_only(self):
        self.scan_etag(can_accept=True, can_resolve=False)
        self.assertEqual(self.page.locator('#etag-list button').count(), 1)
        self.assertTrue(self.button('Preview local acceptance').is_visible())

    def test_etag_accept(self):
        self.scan_etag(can_accept=True, winner='icloud')
        self.assertEqual(self.page.locator('#etag-list button').count(), 2)
        self.assertTrue(self.button('Preview iCloud priority').is_visible())
        self.button('Preview local acceptance').click()
        dialog = self.page.locator('#plan')
        dialog.wait_for()
        target = dict(**SCOPE, id='a'*64, mode='accept')
        self.assertEqual(self.calls[-1], ('etag_preview', target))
        for text in ('look identical', 'provider-specific', 'No data will be transferred', 'unsynced'):
            self.assertIn(text, dialog.inner_text())
        self.assertNotIn('etag_resolve', dict(self.calls))
        self.button('Confirm local acceptance').click()
        self.page.get_by_text('No duplicates found.').wait_for()
        self.assertEqual(self.calls[-2:], [('etag_resolve', dict(**target, token='c'*64, confirm=True)),
                                           ('scan', SCOPE)])

    def scan_held(self):
        link = dict(id='a'*64, label='Alex <img>', icloud_uid='apple-1', google_uid='google-2',
                    differences=[], can_release=True)
        self.responses['scan'].update(groups=[], held_links=[link,
            dict(link, id='b'*64, label='Blocked', differences=['Phone differs']),
            dict(link, id='c'*64, label='Unavailable', can_release=False)])
        self.button('Scan').click()
        self.page.get_by_text('No duplicates found.').wait_for()

    def test_private_held_details(self):
        from card_compare import contact_details

        raw = 'BEGIN:VCARD\nVERSION:3.0\nUID:a\n{}\nEND:VCARD'
        details = contact_details(raw.format('TEL;TYPE=CELL,PREF:1234567\nPHOTO:https://private'),
                                  raw.format('TEL;TYPE=HOME;PREF=2:7654321'), 'local')
        details['google']['phones'][0]['types'].append('<img>')
        link = dict(label='Blocked', icloud_uid='a', google_uid='b', details=details,
                    differences=['TEL: content changed'], can_release=False)
        self.responses['scan'].update(groups=[], held_links=[link])
        self.button('Scan').click()
        self.page.get_by_text('No duplicates found.').wait_for()
        held = self.page.locator('#held-links')
        self.assertNotIn('1234567', held.inner_text())
        self.assertEqual(held.locator('summary').count(), 1)
        held.locator('summary').click()
        for text in ('iCloud · Photos: 1', 'Google · Photos: 0', 'Different · kept local',
                     '1234567 · CELL · PREF: Yes', '7654321 · HOME, <img> · PREF: 2'):
            self.assertIn(text, held.inner_text())
        self.assertEqual(held.locator('img').count(), 0)
        self.assertNotIn('https://private', held.inner_html())

    def test_held_links_without_duplicates(self):
        self.scan_held()
        held = self.page.locator('#held-links')
        self.assertTrue(held.is_visible())
        for text in ('Held UID links', 'Alex <img>', 'apple-1', 'google-2', 'Phone differs',
                     'local sync state', 'contacts', 'mirrors'):
            self.assertIn(text, held.inner_text())
        self.assertEqual(held.locator('img').count(), 0)
        self.assertEqual(held.locator('button:enabled').count(), 1)
        self.responses['scan'] = {'detail': 'Disconnected'}
        self.button('Scan').click()
        self.page.get_by_text('Disconnected').wait_for()
        self.assertFalse(held.is_visible())

    def test_held_release_requires_fresh_individual_preview(self):
        self.scan_held()
        plan = dict(summary='Review Alex', changes=['Reset baseline'], token='d'*64)
        self.responses.update(release_preview=plan, release=dict(summary='Hold released'))
        target = dict(**SCOPE, id='a'*64)
        self.button('Preview release').click()
        dialog = self.page.locator('#plan')
        dialog.wait_for()
        self.assertEqual(self.calls[-1], ('release_preview', target))
        for text in ('Review Alex', 'Reset baseline', 'apple-1', 'google-2'):
            self.assertIn(text, dialog.inner_text())
        self.button('Cancel').click()
        self.assertNotIn('release', dict(self.calls))
        self.assertEqual(dialog.locator('button').count(), 0)
        plan['token'] = 'e'*64
        self.button('Preview release').click()
        self.button('Confirm release').click()
        self.page.get_by_text('Hold released').wait_for()
        self.assertEqual(self.calls[-1], ('release', dict(**target, token='e'*64, confirm=True)))
        self.assertFalse(self.page.locator('#held-links').is_visible())
        self.assertEqual(dialog.locator('button').count(), 0)

    def test_held_invalid_preview_cannot_be_confirmed(self):
        self.scan_held()
        self.responses['release_preview'] = dict(summary='Review', changes=[], token='A'*64)
        self.button('Preview release').click()
        self.page.wait_for_function("!document.querySelector('#workspace').inert")
        self.assertFalse(self.page.locator('#plan').is_visible())
        self.assertIn('Invalid', self.page.locator('#notice').inner_text())
        self.assertNotIn('release', dict(self.calls))

    def test_scan_review_confirm(self):
        p = self.page
        self.button('Scan').click()
        p.get_by_text('Group 0', exact=True).first.wait_for()
        self.assertIn(('scan', SCOPE), self.calls)
        self.assertLess(p.locator('main button').count(), 60)
        self.assertIn('Radicale', p.locator('main').inner_text())
        p.get_by_label('Search groups').fill('Group 399')
        self.button('Group 399').click()
        self.assertEqual(p.locator('main img').count(), 0)
        self.assertTrue(self.button('Preview merge').is_disabled())
        p.get_by_role('radio', name='Keep Contact 1').check()
        p.get_by_role('radio', name='Ali', exact=True).check()
        self.button('Preview merge').click()
        p.get_by_text('Remove copy').wait_for()
        self.assertEqual(self.calls[-1], ('preview', dict(**SCOPE, group='399', confirm_link=False,
                         keepers={'Alpha': '1', 'Beta': '2'}, choices={'FN': 'Ali'})))
        self.button('Cancel').click()
        self.assertNotIn('apply', dict(self.calls))
        self.button('Preview merge').click()
        self.button('Confirm merge').click()
        p.get_by_text('Completed', exact=True).wait_for()
        self.assertIn(('apply', {'token': 'plan', 'confirm': True}), self.calls)

    def test_blocked_group(self):
        group = self.responses['scan']['groups'][0]
        group.update(conflicts={}, blocked_reason='Multiple existing links in this group.')
        group['cards'].pop(1)
        for i, card in enumerate(group['cards']):
            card.update(recommended=False, fields={'UID': [str(i)]})
        self.button('Scan').click()
        self.button('Group 0').click()
        self.assertIn(group['blocked_reason'], self.page.locator('#review').inner_text())
        self.assertEqual(self.page.locator('#review input:checked').count(), 0)
        self.assertTrue(self.button('Preview merge').is_disabled())

    def test_link_confirmation_tracks_selection(self):
        group = self.responses['scan']['groups'][0]
        group['conflicts'] = {}
        for card, uid in zip(group['cards'], ['apple-id', 'another-id', 'google-id']):
            card['fields'] = {'UID': [uid]}
        self.button('Scan').click()
        self.button('Group 0').click()
        preview = self.button('Preview merge')
        self.assertTrue(preview.is_disabled())
        consent = self.page.get_by_role('checkbox', name='Link')
        self.assertEqual(consent.count(), 1)
        consent.check()
        self.assertTrue(preview.is_enabled())
        self.page.get_by_role('radio', name='Keep Contact 1').check()
        self.assertFalse(consent.is_checked())
        self.assertTrue(preview.is_disabled())
        self.page.get_by_role('checkbox', name='Link Alpha: another-id with Beta: google-id').check()
        preview.click()
        self.button('Confirm merge').wait_for()
        self.assertIs(self.calls[-1][1]['confirm_link'], True)
        self.assertEqual(self.calls[-1][1]['keepers'], {'Alpha':'1', 'Beta':'2'})
        for uid in ('another-id', 'google-id'):
            self.assertIn(uid, self.page.locator('#plan').inner_text())
        self.button('Cancel').click()
        self.assertNotIn('apply', dict(self.calls))

    def test_linked_keepers_are_fixed(self):
        group = self.responses['scan']['groups'][0]
        group['conflicts'] = {}
        for i, card in enumerate(group['cards']):
            card.update(linked=i != 1, fields={'UID':[str(i)]})
        self.button('Scan').click()
        self.button('Group 0').click()
        self.assertEqual(self.page.locator('#review input[type=radio]:enabled').count(), 0)
        self.assertEqual(self.page.get_by_role('checkbox', name='Link').count(), 0)
        self.button('Preview merge').click()
        self.button('Confirm merge').wait_for()
        self.assertIs(self.calls[-1][1]['confirm_link'], False)

    def test_personal_keeper(self):
        group = self.responses['scan']['groups'][0]
        group['conflicts'] = {}
        for card in group['cards']:
            card.update(account_match=True, fields={'UID':['1']})
        group['cards'][2].update(locked=True, protected=True)
        self.button('Scan').click()
        self.button('Group 0').click()
        self.assertTrue(self.button('Preview merge').is_disabled())
        self.assertEqual(self.button('Remove protection').count(),0)
        self.button('Protect as personal main card').first.click()
        self.button('Remove protection').wait_for()
        self.assertTrue(self.page.get_by_role('radio', name='Keep Contact 1').is_disabled())
        self.page.get_by_role('checkbox', name='Allow adding missing fields to protected cards').check()
        self.button('Preview merge').click()
        self.button('Confirm merge').wait_for()
        self.assertIs(self.calls[-1][1]['confirm_protected'],True)

    def test_large_group_protection_refresh(self):
        group = self.responses['scan']['groups'][0]
        group['conflicts'] = {}
        group['cards'] = [dict(id=str(i), book='Alpha', label=f'Entry {i}',
                               fields={'UID':[str(i)]}, account_match=True, protected=False,
                               recommended=i == 0) for i in range(400)]
        self.responses['scan']['groups'] = [group]
        self.button('Scan').click()
        self.button('Group 0').click()
        review = self.page.locator('#review')
        self.assertLess(review.bounding_box()['height'], 1500)
        self.button('Protect as personal main card').last.click()
        self.button('Remove protection').wait_for()
        self.assertTrue(self.button('Preview merge').is_enabled())
        self.button('Remove protection').click()
        self.button('Protect as personal main card').first.wait_for()
        self.assertTrue(self.button('Preview merge').is_disabled())
        self.assertIn('Still to protect', review.inner_text())

    def test_mobile_protection_and_error(self):
        p = self.page
        p.set_viewport_size(dict(width=375, height=800))
        self.button('Scan').click()
        self.button('Next').click()
        self.button('Group 12').click()
        self.assertTrue(p.evaluate('document.documentElement.scrollWidth <= innerWidth'))
        self.button('Protect').nth(1).click()
        self.button('Remove protection').wait_for()
        self.assertIn(('protect', dict(**SCOPE, id='1', protected=True)), self.calls)
        self.responses['protect'] = {'detail': 'Contact changed'}
        self.button('Remove protection').click()
        p.get_by_text('Contact changed').wait_for()
        self.assertTrue(self.button('Remove protection').is_visible())

    def test_restore_eligibility(self):
        cards = [dict(id=str(i), group='a', label=f'Entry {i}', restorable=bool(i)) for i in range(2)]
        item = dict(token='backup', created='2026-01-02', pinned=False, status='complete',
                    can_resume=False, can_restore=True, can_restore_all=False, cards=cards)
        self.responses['history']['items'] = [item]
        self.responses['restore_preview'] = dict(token='new', summary='Restore cards', changes=['Restore original'])
        self.page.locator('#workspace:not([inert])').wait_for()
        self.button('Refresh history').click()
        self.page.get_by_text('Select cards', exact=False).first.click()
        self.button('Restore card').first.wait_for()
        self.assertEqual(self.button('Restore all').count(), 0)
        self.assertEqual(self.button('Restore group').count(), 0)
        self.assertEqual(self.button('Restore card').count(), 1)
        self.button('Restore card').click()
        self.button('Confirm restore').wait_for()
        self.assertEqual(self.calls[-1], ('restore_preview', dict(token='backup', ids=['1'])))

    def test_recovery_only_for_resumable_failed_jobs(self):
        items = [dict(token=str(i), created='2026-01-02', pinned=False, status=status,
                      can_resume=resume, can_restore=True, can_restore_all=whole,
                      cards=[dict(id='x', label='Entry', group='a', restorable=False)])
                 for i, (status, resume, whole) in enumerate([
                     ('failed', True, True), ('failed', False, True), ('failed', True, False),
                     ('running', True, True)])]
        self.responses['history']['items'] = items
        self.responses['restore_preview'] = dict(token='new', summary='Recovery', changes=['Recover'])
        self.page.locator('#workspace:not([inert])').wait_for()
        self.button('Refresh history').click()
        self.button('Restore all').first.wait_for()
        self.assertEqual(self.button('Restore all').count(), 1)
        self.assertEqual(self.page.locator('#records details').count(), 0)
        self.button('Restore all').click()
        self.button('Confirm restore').wait_for()
        self.assertEqual(self.calls[-1], ('restore_preview', dict(token='0', ids=[])))

    def test_manual_resume_guidance_and_confirmation(self):
        hint = 'Check manifest.json <img src=x>'
        self.responses['history']['items'] = [dict(token='pending', created='2026-01-02',
            status='failed', can_resume=True, resume_hint=hint, can_restore_all=False, cards=[])]
        self.page.locator('#workspace:not([inert])').wait_for()
        self.button('Refresh history').click()
        self.button('Resume').wait_for()
        self.assertIn(hint, self.page.locator('#records').inner_text())
        self.assertEqual(self.button('Restore all').count(), 0)
        self.button('Resume').click()
        self.assertIn(hint, self.page.locator('#plan').inner_text())
        self.assertNotIn('resume', dict(self.calls))
        self.button('Confirm resume').click()
        self.page.wait_for_load_state('networkidle')
        self.assertIn(('resume', dict(token='pending', confirm=True)), self.calls)

    def test_backup_management_and_recovery(self):
        p = self.page
        cards = [dict(id=str(i), group=g, label=f'Entry {i}') for i, g in enumerate(['a', 'a', 'b'])]
        item = dict(token='backup', created='2026-01-02', pinned=False, status='paused',
                    can_resume=True, can_restore=True, cards=cards)
        self.responses['history']['items'] = [item]
        self.responses['restore_preview'] = dict(token='new', summary='Restore cards', changes=['Restore original'])
        p.locator('#workspace:not([inert])').wait_for()
        self.button('Refresh history').click()
        link = p.get_by_role('link', name='Download backup')
        link.wait_for()
        self.assertEqual(link.get_attribute('href'), '/api/duplicates/download/backup')
        item['pinned'] = True
        self.button('Pin').click()
        self.button('Unpin').wait_for()
        self.assertIn(('pin', dict(token='backup', pinned=True)), self.calls)
        p.get_by_label('Retention days').fill('45')
        self.button('Save retention').click()
        p.wait_for_load_state('networkidle')
        self.assertIn(('retention', dict(days=45)), self.calls)
        p.get_by_text('Select cards', exact=False).first.click()
        for name, ids in [('Restore card', ['0']), ('Restore group', ['0', '1']), ('Restore all', [])]:
            self.button(name).first.click()
            p.get_by_text('Restore original').wait_for()
            self.assertEqual(self.calls[-1], ('restore_preview', dict(token='backup', ids=ids)))
            self.assertNotIn('restore', dict(self.calls))
            self.button('Cancel' if ids else 'Confirm restore').click()
        p.locator('#workspace:not([inert])').wait_for()
        self.button('Resume').click()
        self.assertIn(('restore', dict(token='new', confirm=True)), self.calls)
        self.assertNotIn('resume', dict(self.calls))
        self.button('Confirm resume').click()
        p.wait_for_load_state('networkidle')
        self.assertIn(('resume', dict(token='backup', confirm=True)), self.calls)

    def test_interruption_requires_new_decision(self):
        p = self.page
        self.responses['apply'] = {'detail': 'Connection lost'}
        self.button('Scan').click()
        p.get_by_role('radio', name='Alice', exact=True).check()
        self.button('Preview merge').click()
        self.button('Confirm merge').click()
        p.get_by_text('Connection lost', exact=False).wait_for()
        self.assertEqual(self.calls[-1], ('history', {}))
        self.assertFalse(self.button('Confirm merge').is_visible())
        self.assertFalse(self.button('Preview merge').is_visible())
        self.assertEqual([a for a, _ in self.calls].count('apply'), 1)
        self.assertEqual(p.locator('#notice').get_attribute('role'), 'alert')


if __name__ == '__main__':
    unittest.main()