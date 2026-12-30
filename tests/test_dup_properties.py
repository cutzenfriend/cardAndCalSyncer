import unittest
from types import SimpleNamespace

from dup_cards import Invalid, describe, groups, parse, plan


def card(book, uid, *lines):
    raw = '\r\n'.join(['BEGIN:VCARD', 'VERSION:3.0', 'UID:' + uid, 'FN:Sam',
                       'EMAIL:sam@example.org', *lines, 'END:VCARD', ''])
    row = describe(book, uid, SimpleNamespace(uid=uid, raw=raw), 'etag')
    row.update(locked=False, unsupported=False, account_match=False)
    return row


class DuplicateProperties(unittest.TestCase):
    def test_no_shared_keeper(self):
        a, b = card('icloud', '1'), card('google', '2')
        (group, members), = groups([a, b])
        self.assertFalse(any(c['recommended'] for c in group['cards']))
        self.assertFalse(group['blocked_reason'])
        keep = {'icloud': a['id'], 'google': b['id']}
        with self.assertRaises(Invalid):
            plan(group, members, {}, {}, confirm_link=True)
        for consent in (False, None, 1, 'true'):
            with self.assertRaisesRegex(Invalid, 'UID'):
                plan(group, members, keep, {}, confirm_link=consent)
        after = plan(group, members, keep, {}, confirm_link=True)
        for c in members:
            self.assertIn('UID:' + c['uid'], after[c['id']])

    def test_protected_original_and_shared_copy(self):
        a, b = card('icloud', 'original'), card('google', 'copy')
        copy = card('icloud', 'copy', 'TEL:12345678')
        a.update(account_match=True, protected=True)
        keep = {'icloud': a['id'], 'google': b['id']}
        (group, members), = groups([a, b, copy])
        with self.assertRaisesRegex(Invalid, 'personal'):
            plan(group, members, keep, {}, True, True)
        b['protected'] = True
        (group, members), = groups(members)
        with self.assertRaisesRegex(Invalid, 'UID'):
            plan(group, members, keep, {}, True)
        with self.assertRaisesRegex(Invalid, 'adding'):
            plan(group, members, keep, {}, confirm_link=True)
        after = plan(group, members, keep, {}, True, True)
        self.assertIsNone(after[copy['id']])
        for key in keep.values():
            self.assertIn('TEL:12345678', after[key])

    def test_select_whole_property(self):
        en, de = 'NOTE;LANGUAGE=en:Gift', 'NOTE;LANGUAGE=de:Gift'
        (group, members), = groups([card('a', '1', en), card('a', '2', de), card('b', '1', en)])
        keep = {c['book']: c['id'] for c in members if c['uid'] == '1'}
        self.assertCountEqual(group['conflicts'].get('NOTE', []), [en, de])
        for choices in ({}, {'NOTE': 'Gift'}):
            with self.assertRaises(Invalid):
                plan(group, members, keep, choices)
        for choice in (en, de):
            after = plan(group, members, keep, {'NOTE': choice})
            for key in keep.values():
                self.assertEqual([line for k, _, line, _ in parse(after[key]) if k == 'NOTE'], [choice])
    def test_existing_links_pin_endpoints(self):
        a, b = card('icloud', '1'), card('google', '2')
        c, d = card('icloud', '3', 'TEL:12345678'), card('google', '4')
        def link(*cards):
            return {r['book']: dict(uid=r['uid'], href=r['href']) for r in cards}
        links = [link(a, b)]
        self.assertEqual(list(groups([a, b], links)), [])
        (plain, _), = groups([a, b, c])
        (group, members), = groups([a, b, c], links)
        self.assertNotEqual(group['id'], plain['id'])
        keep = {'icloud': a['id'], 'google': b['id']}
        self.assertEqual({r['book']:r['id'] for r in group['cards'] if r['linked']}, keep)
        after = plan(group, members, keep, {})
        self.assertIsNone(after[c['id']])
        for key in keep.values():
            self.assertIn('TEL:12345678', after[key])
        with self.assertRaises(Invalid):
            plan(group, members, dict(keep, icloud=c['id']), {}, True, True)
        (blocked, rows), = groups([a, b, c, d], links + [link(c, d)])
        self.assertTrue(blocked['blocked_reason'])
        with self.assertRaises(Invalid):
            plan(blocked, rows, keep, {}, True, True)
        links[0]['icloud']['href'] = 'moved'
        with self.assertRaises(Invalid):
            list(groups([a, b, c], links))
