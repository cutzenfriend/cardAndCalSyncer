import unittest
from types import SimpleNamespace

from dup_cards import describe, groups, plan, parse


def row(book, uid, *lines, protected=True, version='3.0'):
    raw = '\r\n'.join(['BEGIN:VCARD', 'VERSION:' + version, 'UID:' + uid, 'FN:Test',
                       *lines, 'END:VCARD', ''])
    c = describe(book, uid, SimpleNamespace(uid=uid, raw=raw), 'etag')
    c.update(account_match=False, protected=protected, unsupported=False, locked=False)
    return c


def review(a, b, *copies, consent=False):
    (group, members), = groups([a, b, *copies])
    return plan(group, members, {c['book']: c['id'] for c in (a, b)}, {}, consent, True)


class MergeValues(unittest.TestCase):
    def test_keep_both_original_emails_without_writes(self):
        a = row('icloud', 'a', 'EMAIL;type=INTERNET;type=HOME;type=pref:user@example.org')
        b = row('google', 'b', 'EMAIL;TYPE=internet:user@EXAMPLE.ORG')
        copies = [row('icloud', str(i), 'EMAIL:user@example.org', protected=False) for i in range(120)]
        result = review(a, b, *copies, consent=True)
        for c in a, b:
            self.assertEqual(result[c['id']], c['raw'])
        self.assertEqual(review(a, b, *copies), result)
        self.assertEqual(list(result.values()).count(None), 120)

    def test_phone_format_and_extensions(self):
        a = row('icloud', 'a', 'TEL;type=CELL;type=VOICE:+49 (30) 123-4567')
        b = row('google', 'b', 'TEL;TYPE=voice,cell:tel:+49301234567')
        extras = ['TEL:0301234567', 'TEL:tel:+49301234567;ext=42',
                  'TEL:tel:+49301234567;ext=43', 'TEL:+49301234568']
        copy = row('icloud', 'c', 'TEL:+49.30.1234567', *extras, protected=False)
        result = review(a, b, copy, consent=True)
        for c in a, b:
            self.assertEqual([line for k, _, line, _ in parse(result[c['id']]) if k == 'TEL'],
                             [parse(c['raw'])[-1][2], *extras])

    def test_untyped_phone_defaults_to_voice_only_in_vcard_3(self):
        for version in ('3.0', '4.0'):
            for kind in ('FAX', 'PAGER', 'TEXT', 'VOICE'):
                with self.subTest(version=version, kind=kind):
                    typed = f'TEL;TYPE={kind}:12345678'
                    plain = 'TEL:1234-5678'
                    a = row('icloud', 'a', typed, version=version)
                    b = row('icloud', 'b', plain, version=version, protected=False)
                    (group, members), = groups([a, b])
                    result = plan(group, members, {'icloud': a['id']}, {}, True)
                    expected = [typed]
                    if version == '3.0' and kind != 'VOICE':
                        expected.append(plain)
                    self.assertEqual([line for k, _, line, _ in parse(result[a['id']])
                                      if k == 'TEL'], expected)

    def test_new_fields_prefer_specific_representation_in_either_order(self):
        a = row('icloud', 'a', 'EMAIL:user@example.org')
        b = row('google', 'b', 'EMAIL:user@example.org')
        x = row('icloud', 'x', 'EMAIL:user@example.org', 'TEL:+49301234567', protected=False)
        y = row('icloud', 'y', 'EMAIL:user@example.org', 'TEL;TYPE=HOME,VOICE:+49 30 1234567', protected=False)
        for donors in [(x, y), (y, x)]:
            for raw in filter(None, review(a, b, *donors, consent=True).values()):
                self.assertEqual([line for k, _, line, _ in parse(raw) if k == 'TEL'],
                                 ['TEL;TYPE=HOME,VOICE:+49 30 1234567'])

    def test_explicit_uri_and_quoted_types(self):
        a = row('icloud', 'a', 'TEL;TYPE="CELL":+49 30 1234567')
        b = row('google', 'b', 'TEL;VALUE=uri;TYPE=cell:tel:+49301234567')
        result = review(a, b, consent=True)
        for c in a, b:
            self.assertEqual(result[c['id']], c['raw'])

    def test_distinct_labels_metadata_and_mailboxes(self):
        a = row('icloud', 'a', 'EMAIL;TYPE=HOME:test@example.org')
        b = row('google', 'b', 'EMAIL:test@example.org')
        extras = ['EMAIL;TYPE=WORK:test@example.org', 'EMAIL:Test@example.org',
                  'EMAIL:test+tag@example.org', 'EMAIL;X-CUSTOM=private:test@example.org',
                  'item1.EMAIL:test@example.org', 'item1.X-ABLabel:Shared']
        copy = row('icloud', 'c', *extras, protected=False)
        for raw in filter(None, review(a, b, copy, consent=True).values()):
            for field in extras:
                self.assertIn(field, raw.splitlines())
