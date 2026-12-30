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
        (group, members), = groups([card('a', '1'), card('b', '2')])
        self.assertFalse(any(c['recommended'] for c in group['cards']))
        self.assertIn('Blocked', group['confidence'])
        self.assertIn('UID', group['blocked_reason'])
        with self.assertRaisesRegex(Invalid, 'UID'):
            plan(group, members, {}, {})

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
