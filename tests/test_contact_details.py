import json
import unittest

import card_compare as compare


def card(*lines):
    return '\r\n'.join(('BEGIN:VCARD', 'VERSION:3.0', 'UID:a', *lines, 'END:VCARD'))


class ContactComparison(unittest.TestCase):
    def test_details_redact_non_phone_payloads(self):
        raw = card('TEL;VALUE=uri:https://secret', 'TEL;ENCODING=b:YWJj',
                   'TEL:data:image/jpeg;base64,YWJj')
        details = compare.contact_details(raw, card(), 'sync')
        self.assertEqual([phone['number'] for phone in details['icloud']['phones']],
                         ['Unsupported format'] * 3)
        self.assertEqual(compare.contact_details('not a card', raw, 'sync'), {})

    def test_mobile_ambiguous_attributes_do_not_gain_voice_equivalence(self):
        for extra in (';TYPE=CELL', ';TYPE=PREF;PREF=1', ';VALUE=TEXT;VALUE=URI'):
            with self.subTest(extra=extra):
                left = card(f'TEL;TYPE=CELL{extra}:tel:+49301234567')
                right = card(f'TEL;TYPE=CELL,VOICE{extra}:tel:+49301234567')
                self.assertEqual(compare.differences(left, right), ['TEL: content changed'])

    def test_private_details_show_only_phone_and_photo_summary(self):
        left = card('g.TEL;TYPE="CELL,VOICE";TYPE=PREF:+49301234567',
                    'PHOTO;ENCODING=b:YWJj', 'NOTE:secret')
        right = card('TEL;TYPE=HOME;PREF=2:1234567', 'PHOTO:https://private')
        details = compare.contact_details(left, right, 'local')
        self.assertEqual(details['icloud']['phones'], [dict(number='+49301234567',
                         types=['CELL', 'VOICE'], pref='Yes')])
        self.assertEqual(details['google']['phones'], [dict(number='1234567',
                         types=['HOME'], pref='2')])
        self.assertEqual(details['icloud']['photo_count'], 1)
        self.assertEqual(details['google']['photo_count'], 1)
        self.assertEqual(details['photo_status'], 'Different · kept local')
        for private in ('YWJj', 'secret', 'https:', 'private'):
            self.assertNotIn(private, json.dumps(details))
        self.assertEqual(compare.contact_details(left, left, 'sync')['photo_status'], 'Same')
        self.assertEqual(compare.contact_details(card(), card(), 'sync')['photo_status'], 'None')

    def test_mobile_voice_only_for_unambiguous_numbers(self):
        for pref in ('', ';TYPE=PREF', ';PREF=1'):
            left = f'TEL;TYPE=CELL{pref}:+49 (30) 123-4567'
            right = f'TEL;TYPE=voice,cell{pref}:tel:+49301234567'
            self.assertEqual(compare.differences(card(left), card(right)), [])
            other = 'TEL;TYPE=HOME:+49301234567'
            self.assertIn('TEL: content changed', compare.differences(
                card(left, other), card(right, other)))
        for extra in (';TYPE=PREF', ';PREF=2', ';X-ATTR=private', ';TYPE=WORK'):
            reasons = compare.differences(card('TEL;TYPE=CELL:+49301234567'),
                                          card(f'TEL;TYPE=CELL,VOICE{extra}:+49301234567'))
            self.assertEqual(reasons, ['TEL: content changed'])
        for value in ('123', '1--234567', '1234567;ext=2', '123)4567'):
            self.assertTrue(compare.differences(card('TEL;TYPE=CELL:' + value),
                                                card('TEL;TYPE=CELL,VOICE:' + value)))

    def test_local_photos_only_ignored_across_books(self):
        left = card('g.PHOTO:https://private', 'g.TEL:1234567', 'g.X-ABLabel:Test')
        right = card('b.TEL:1234567', 'b.X-ABLabel:Test')
        local = dict(cross_book=True, photo_policy='local')
        self.assertEqual(compare.differences(left, right, **local), [])
        self.assertIn('TEL: group changed', compare.differences(
            left, right.replace('b.TEL', 'c.TEL'), **local))
        for options in [dict(photo_policy='local'), dict(cross_book=True)]:
            self.assertIn('PHOTO: count changed', compare.differences(left, right, **options))
