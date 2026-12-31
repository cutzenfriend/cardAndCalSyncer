import unittest

from card_compare import differences


def card(*lines):
    return '\r\n'.join(('BEGIN:VCARD', 'VERSION:3.0', 'UID:a', 'FN:Test', *lines, 'END:VCARD'))


class EtagFormat(unittest.TestCase):
    def test_mobile_spacing_only_across_books(self):
        a = card('g.TEL;TYPE=CELL;PREF=1:+49  30   1234567', 'g.X-ABLabel:One')
        b = card('g.TEL;TYPE=CELL;PREF=1:+49 30 1234567', 'g.X-ABLabel:One')
        self.assertEqual([], differences(a, b, cross_book=True))
        self.assertIn('TEL: content changed', differences(a, b))
        for old, new in [('CELL', 'HOME'), ('CELL', 'CELL,X-OTHER'), ('PREF=1', 'PREF=2'),
                         (';PREF=1', ''), ('1234567', '1234568'), ('1234567', '1234567;ext=2'),
                         ('g.TEL', 'h.TEL'), ('One', 'Two'), ('49 30', '49\t30'),
                         ('PREF=1', 'PREF=1;X-OTHER=2')]:
            with self.subTest(new=new):
                self.assertTrue(differences(a, b.replace(old, new), cross_book=True))

    def test_voice_is_not_implicit_for_home_or_work(self):
        for kind in ('HOME', 'WORK'):
            a = card(f'TEL;TYPE={kind}:+49  30 1234567')
            b = card(f'TEL;TYPE={kind},VOICE:+49301234567')
            self.assertTrue(differences(a, b, cross_book=True))

    def test_note_nfc_only_across_books(self):
        a = card('g.NOTE:Cafe\u0301\\NZoom', 'g.X-ABLabel:One')
        b = card('g.NOTE:Café\\nZoom', 'g.X-ABLabel:One')
        self.assertEqual([], differences(a, b, cross_book=True))
        self.assertIn('NOTE: content changed', differences(a, b))
        self.assertTrue(differences(card('NOTE:\\n\u0303'), card('NOTE:\\ñ'), cross_book=True))
        for changed in ('Cafe', 'Café ', 'Café\\n', 'Café\\', 'Ｃafé'):
            with self.subTest(changed=changed):
                self.assertTrue(differences(a, b.replace('Café', changed), cross_book=True))
        for prop in ('X-CUSTOM', 'NOTE;X-OPAQUE=1', 'X-ABLabel'):
            self.assertTrue(differences(card(prop + ':Cafe\u0301'), card(prop + ':Café'),
                                        cross_book=True))
