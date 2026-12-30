"""Transfer compatibility at the CLI and duplicate-plan boundaries."""
import unittest

from dup_cards import Invalid, groups, plan
from test_dup_properties import card
import test_linked_fields as fields


def preview(*cards):
    (group, members), = groups(cards)
    keep = {c['book']: c['id'] for c in cards[:2]}
    return plan(group, members, keep, {}, confirm_link=True)


MAP = 'CLIENTPIDMAP:1;urn:uuid:11111111-1111-4111-8111-111111111111'
OTHER = 'clientpidmap;X-TEST="a:b":1;urn:uuid:22222222-2222-4222-8222-222222222222'
EMAIL = 'item2.EMAIL;TYPE=home;pId=1.1:other@example.org'


def v4(book, uid, *lines):
    row = card(book, uid, *lines)
    row['raw'] = row['raw'].replace('VERSION:3.0', 'VERSION:4.0')
    return row


class LinkCompatibility(unittest.TestCase):
    def test_conflicting_maps_in_both_directions(self):
        for reverse in (False, True):
            b = self.books('version:4.0\n' + MAP, 'VERSION:4.0\n' + OTHER)
            self.blocked(b, b.google if reverse else b.apple, EMAIL, 'PID')

    def test_extra_copy_cannot_reinterpret_pid(self):
        a, b = v4('icloud', '1', MAP), v4('google', '2', MAP)
        for lines in [(OTHER, EMAIL), (EMAIL,), (MAP, OTHER, EMAIL), (MAP, MAP, EMAIL),
                      (MAP, 'TEL;PID=1.1,2.9:123'), (MAP, 'TEL;PID=1.1;pid=2.1:123'),
                      (MAP, 'TEL;PID=1:123'), (MAP, 'TEL;PID="1.9":123'),
                      (MAP, 'TEL;PID=1.1:123', 'TEL;PID=1.1:456')]:
            with self.subTest(lines=lines), self.assertRaisesRegex(Invalid, 'PID'):
                preview(a, b, v4('icloud', '3', *lines))
        with self.assertRaisesRegex(Invalid, 'PID'):
            preview(a, v4('google', '2'), v4('icloud', '3', MAP, EMAIL))
        after = preview(a, b, v4('icloud', '3', MAP, EMAIL))
        for keeper in (a, b):
            self.assertIn(EMAIL, after[keeper['id']])

    def test_merge_cannot_create_duplicate_pid(self):
        a = v4('icloud', '1', MAP, EMAIL)
        b = v4('google', '2', MAP, EMAIL.replace('other@', 'changed@'))
        with self.assertRaisesRegex(Invalid, 'PID'):
            preview(a, b)

    def test_one_uri_cannot_have_ambiguous_indices(self):
        a = v4('icloud', '1', MAP, MAP.replace(':1;', ':2;'), EMAIL)
        with self.assertRaisesRegex(Invalid, 'PID'):
            preview(a, v4('google', '2', MAP))

    def test_matching_maps_round_trip(self):
        b = self.books('version:4.0\n' + MAP, 'VERSION:4.0\n' + MAP.lower())
        b.apple.write_text(b.apple.read_text().replace('FN:Original', 'FN:Edited\n' + EMAIL))
        b.sync()
        self.assertIn(EMAIL, b.google.read_text())
        b.google.write_text(b.google.read_text().replace('other@', 'changed@'))
        b.sync()
        self.assertIn('pId=1.1:changed@', b.apple.read_text())
        before = b.snapshot()
        b.sync()
        self.assertEqual(before, b.snapshot())

    def books(self, apple, google):
        fixture = fields.LinkedFields()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        b = fixture.book
        for path, version in [(b.apple, apple), (b.google, google)]:
            path.write_text(path.read_text().replace('VERSION:3.0', version))
        fixture.seed('', '')
        return b

    def blocked(self, b, source, extra, reason):
        source.write_text(source.read_text().replace('FN:Original', 'FN:Edited\n' + extra))
        before = b.snapshot()
        for _ in range(2):
            self.assertIn(reason, b.sync(success=False))
            self.assertEqual(before, b.snapshot())
            self.assertFalse(b.guard.exists())

    def test_partial_birthday_never_crosses_versions(self):
        for reverse in (False, True):
            versions = ['VERSION:4.0', 'VERSION:3.0\nN:Original;;;;']
            b = self.books(*(versions[::-1] if reverse else versions))
            self.blocked(b, b.google if reverse else b.apple, 'BDAY:--0203', 'VERSION')

    def test_extra_copy_requires_one_compatible_version(self):
        a, b = card('icloud', '1'), card('google', '2')
        for version in ('VERSION:4.0', 'VERSION:3.0\r\nversion:3.0', 'VERSION;X=1:3.0',
                        'VERSION:unknown', 'X-NOVERSION:3.0'):
            copy = card('icloud', '3', 'BDAY:--0203')
            copy['raw'] = copy['raw'].replace('VERSION:3.0', version)
            with self.subTest(version=version), self.assertRaisesRegex(Invalid, 'VERSION'):
                preview(a, b, copy)
