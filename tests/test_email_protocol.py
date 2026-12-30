import unittest
from contextlib import nullcontext
from unittest.mock import AsyncMock

from vdirsyncer.vobject import Item

from card_compare import differences
from linked_sync import LinkedStorage
from test_merge_values import review, row


SHARED = 'EMAIL:shared@x.org'
X400 = 'EMAIL;TYPE=X400:t@x.org'
MIXED = 'EMAIL;TYPE=INTERNET,X400:t@x.org'


def grouped(book, uid, line, protected=True):
    return row(book, uid, SHARED, f'{uid}.{line}', f'{uid}.X-ABLabel:One', protected=protected)


class EmailProtocol(unittest.IsolatedAsyncioTestCase):
    def test_grouped_merge_keeps_both_protocols(self):
        a = grouped('icloud', 'a', X400)
        b = grouped('google', 'b', X400)
        c = grouped('icloud', 'c', MIXED, protected=False)
        result = review(a, b, c, consent=True)
        for keeper in a, b:
            raw = result[keeper['id']]
            self.assertIn(MIXED, raw)
            self.assertIn(X400, raw)
            self.assertEqual(raw.count('.X-ABLabel:One'), 2)

    async def test_linked_readback_holds_protocol_loss(self):
        a = grouped('icloud', 'a', X400)
        b = grouped('google', 'b', X400)
        change = Item(grouped('icloud', 'a', MIXED)['raw'])
        storage = AsyncMock()
        storage.get.side_effect = [(Item(b['raw']), 'old'), (Item(b['raw']), 'new')]
        storage.update.return_value = 'new'
        linked = LinkedStorage(storage, 'google', [{'icloud': a, 'google': b}], lambda link: nullcontext())
        with self.assertRaisesRegex(ValueError, 'held for review: EMAIL'):
            await linked.update('b', change, 'old')
        self.assertNotIn('b', linked.updated_hashes)

    def test_simple_merge_never_subsumes_unknown_protocols(self):
        for first, second in [(X400, MIXED), ('EMAIL:t@x.org', X400),
                              ('EMAIL;TYPE=HOME,X-ALT:t@x.org', 'EMAIL;TYPE=HOME,X-ALT,INTERNET:t@x.org')]:
            for left, right in [(first, second), (second, first)]:
                with self.subTest(left=left, right=right):
                    a = row('icloud', 'a', SHARED, left)
                    b = row('google', 'b', SHARED, left)
                    c = row('icloud', 'c', SHARED, right, protected=False)
                    for raw in filter(None, review(a, b, c, consent=True).values()):
                        self.assertIn(right, raw.splitlines())
                        self.assertIn(left, raw.splitlines())

    def test_internet_default_with_standard_labels(self):
        for labels in ('', ';TYPE=HOME', ';TYPE=WORK,PREF'):
            with self.subTest(labels=labels):
                a = grouped('icloud', 'a', f'EMAIL{labels}:t@x.org')
                b = grouped('google', 'b', f'EMAIL{labels};type=internet:t@x.org')
                self.assertFalse(differences(a['raw'], b['raw'], cross_book=True))
                self.assertEqual(review(a, b), {c['id']: c['raw'] for c in (a, b)})
