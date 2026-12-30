import unittest

import dup_cards
from card_compare import differences, field_key


def card(*lines, uid='a', version='3.0'):
    return '\r\n'.join(['BEGIN:VCARD', 'VERSION:' + version, 'UID:' + uid,
                        'FN:Person', *lines, 'END:VCARD', ''])


class Compare(unittest.TestCase):
    def test_exact_multiset_and_private_diagnostics(self):
        before = card('NOTE:secret', 'NOTE:secret', 'X-SECRET:confidential', 'REV:1')
        self.assertEqual([], differences(before, card('PRODID:other', 'X-SECRET:confidential',
                                                      'NOTE:secret', 'NOTE:secret')))
        reasons = differences(before, card('NOTE:secret', 'X-SECRET:private'))
        self.assertEqual(['NOTE: count changed', 'custom property: content changed'], reasons)

    def test_identity_and_local_metadata(self):
        before = card('SOURCE:uri', 'X-ABME:1')
        after = card(uid='b')
        self.assertEqual({'SOURCE', 'X-ABME', 'UID'},
                         {r.split(':')[0] for r in differences(before, after)})
        self.assertEqual([], differences(before, after, cross_book=True))
        self.assertTrue(differences(before, card(version='4.0'), cross_book=True))
        for bad in ['secret', card(uid=''), card('UID:b'), card('VERSION:3.0'),
                    card('TEL;PID=1.1:123', version='4.0')]:
            with self.subTest(bad=bad):
                self.assertTrue(differences(bad, bad, cross_book=True))

    def test_pid_stays_significant(self):
        before = card('CLIENTPIDMAP:1;urn:x', 'EMAIL;PID=2.1:x@y', version='4.0')
        self.assertFalse(differences(before, before))
        for after in [before.replace('urn:x', 'urn:y'), before.replace('2.1', '3.1')]:
            self.assertTrue(differences(before, after, cross_book=True))

    def test_group_bundles(self):
        before = card('a.EMAIL:a@b', 'a.X-ABLabel:One', 'b.EMAIL:b@c', 'b.X-ABLabel:Two')
        after = card('d.X-ABLabel:Two', 'c.EMAIL:a@b', 'c.X-ABLabel:One', 'd.EMAIL:b@c')
        self.assertEqual([], differences(before, after))
        swapped = after.replace('d.X-', 'c.X-').replace('c.X-ABLabel:One', 'd.X-ABLabel:One')
        self.assertIn('EMAIL: group changed', differences(before, swapped))
        self.assertTrue(differences(after, after.replace('c.', 'd.')))
        self.assertTrue(differences(card('a.NOTE:z'), card('NOTE:z')))
        fields = dup_cards.parse(card('a.X-Thing;X-Param="a:b":raw', 'b.X-Thing;X-Param="a:b":raw'))
        self.assertEqual(1, len({field_key(f, '3.0') for f in fields[-2:]}))

    def test_endpoints(self):
        before = card('i.TEL;TYPE=voice:+1234-5678', 'EMAIL;TYPE=home,internet:Me@DOMAIN')
        after = card('j.TEL;VALUE=uri:tel:+12 (34) 56-78', 'EMAIL;TYPE=HOME:Me@domain')
        self.assertEqual([], differences(before, after))
        for changed in [after.replace('HOME', 'HOME,work'), after.replace('Me', 'me'),
                        after.replace('+12', '0012'), after.replace('HOME', 'HOME;PREF=1')]:
            self.assertTrue(differences(before, changed))
        self.assertTrue(differences(before.replace('3.0', '4.0'), after.replace('3.0', '4.0')))

    def test_calendar_dates(self):
        for name in ['BDAY', 'ANNIVERSARY']:
            def dated(value):
                return card(name + ':' + value)
            self.assertFalse(differences(dated('20000229'), dated('2000-02-29')))
            self.assertFalse(differences(dated('--0229'), dated('--02-29')))
            self.assertTrue(differences(dated('--0229'), dated('2000-02-29')))
            self.assertTrue(differences(dated('20010229'), dated('2001-02-29')))
            self.assertTrue(differences(dated('20000229'), card(name + ';VALUE=text:20000229')))

    def test_text_structure(self):
        for a, b in [(r'N:Smith;Jo', r'N:Smith;Jo;;;'),
                     (r'ADR;TYPE=home:;;a\;b;Town', r'ADR;TYPE=HOME:;;a\;b;Town;;;'),
                     (r'ORG:Co;Unit;', r'ORG:Co;Unit'), (r'NOTE:a\nb', r'NOTE:a\Nb')]:
            with self.subTest(a=a):
                self.assertEqual([], differences(card(a), card(b)))
        for a, b in [(r'N:A\;B', 'N:A;B'), ('ORG:A;B', 'ORG:B;A'),
                     ('ADR:;;Town', 'ADR:;;;Town'), (r'NOTE:a\\n', r'NOTE:a\n'),
                     ('NOTE:a ', 'NOTE:a'), ('IMPP:x:A', 'IMPP:x:a'),
                     ('X-SECRET;X-A=b:Z', 'X-SECRET;X-A=B:Z')]:
            self.assertTrue(differences(card(a), card(b)))

    def test_http_origin_only(self):
        before = card('URL:HTTPS://Example.org')
        self.assertFalse(differences(before, card('URL:https://example.org/')))
        for suffix in ['/p', '?', '#', ':443', '//']:
            self.assertTrue(differences(before, card('URL:https://example.org' + suffix)))
        for url in ['https://x/a', 'ftp://x', 'https://x?a', 'https://user@x']:
            self.assertTrue(differences(card('URL:' + url), card('URL:' + url + '/')))

    def test_photo_binary_and_metadata(self):
        before = card('PHOTO;ENCODING=b;TYPE=JPEG:YWJjZA==')
        for line in ['PHOTO;TYPE=jpeg;ENCODING=BASE64:YWJj\r\n ZA==',
                     'PHOTO:data:image/jpeg;base64,YWJjZA==',
                     'PHOTO;MEDIATYPE=image/jpeg;VALUE=uri:data:image/jpeg;base64,YWJjZA==']:
            self.assertFalse(differences(before, card(line)))
        for line in ['PHOTO;ENCODING=b;TYPE=JPEG:ZWJjZA==',
                     'PHOTO;ENCODING=b;TYPE=PNG:YWJjZA==',
                     'PHOTO;ENCODING=b;TYPE=JPEG;PREF=1:YWJjZA==',
                     'PHOTO;ENCODING=b;TYPE=JPEG:YW!JjZA==']:
            self.assertTrue(differences(before, card(line)))
            hash(field_key(dup_cards.parse(card(line))[-1], '3.0'))

    def test_ambiguous_names_do_not_hide_data(self):
        self.assertTrue(differences(card('ſOURCE:private'), card(), cross_book=True))
        self.assertTrue(differences(card('a.EMAIL:a@b', 'A.X-ABLabel:One'),
                                    card('b.EMAIL:a@b', 'c.X-ABLabel:One')))