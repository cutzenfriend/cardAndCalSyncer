import unittest

import contact_guard
import test_linked_sync as cli
from test_linked_fields import provider
from test_merge_values import row, review
from dup_cards import conflicts


class Readback(unittest.TestCase):
    def setUp(self):
        self.b = cli.LinkedSync()
        self.addCleanup(self.b.doCleanups)
        self.b.setUp()

    def test_normalized_update_converges(self):
        b = self.b
        b.put(b.apple, 'apple', 'Edit\r\nBDAY:1999-02-01\r\nTEL;TYPE=CELL:+1 555 123 4567'
              '\r\nEMAIL;type=HOME;type=INTERNET:extra@example.org')
        b.sync(prefix=provider("item = Item(item.raw.replace('1999-02-01', '19990201')"
                               ".replace('+1 555 123 4567', '+15551234567')"
                               ".replace('type=HOME;type=INTERNET', 'TYPE=internet,home'))"))
        self.assertIn('BDAY:19990201', b.google.read_text())
        self.assertFalse(b.guard.exists())
        before = b.snapshot()
        b.sync()
        self.assertEqual(before, b.snapshot())
        b.assert_pair('Edit')

    def test_error_names_field_without_values(self):
        b = self.b
        b.put(b.apple, 'apple', 'Edit\r\nBDAY:1999-02-01')
        log = b.sync(success=False, prefix=provider("item = Item(item.raw.replace('1999-02-01', '1998-02-01'))"))
        self.assertIn('held for review', log)
        self.assertIn('BDAY', log)
        self.assertNotIn('1999-02-01', log)
        self.assertNotIn('1998-02-01', log)
        self.assertTrue(contact_guard.load_guard(b.guard))


class MergeReadback(unittest.TestCase):
    def test_non_ascii_type_is_not_an_ascii_alias(self):
        from card_compare import differences
        raw = row('icloud', 'a', 'TEL;TYPE=faß:12345678')['raw']
        self.assertTrue(differences(raw, raw.replace('faß', 'FASS')))

    def test_birthdays(self):
        a = row('icloud','a','EMAIL:t@example.org','BDAY:1998-02-01')
        b = row('google','b','EMAIL:t@example.org','BDAY:19980201')
        self.assertFalse(conflicts([a,b]))
        self.assertEqual(review(a,b), {c['id']:c['raw'] for c in (a,b)})
        for date in ('--0201','19990201'):
            other = row('google','c','BDAY:'+date)
            self.assertEqual(len(conflicts([a,b,other])['BDAY']), 2)

    def test_grouped_address(self):
        a = row('icloud','a','EMAIL:t@example.org','item1.ADR;type=home:;;Test;A;;;','item1.X-ABLabel:My label')
        b = row('google','b','EMAIL:t@example.org','item8.ADR;TYPE=HOME:;;Test;A;;;','item8.X-ABLabel:My label')
        self.assertEqual(review(a,b), {c['id']:c['raw'] for c in (a,b)})
        copy = row('icloud','c','EMAIL:t@example.org','item1.ADR;TYPE=HOME:;;Test;B;;;','item1.X-ABLabel:Other',protected=False)
        for raw in review(a,b,copy,consent=True).values():
            if raw:
                self.assertEqual(raw.count('.ADR;'), 2)
                self.assertIn('X-ABLabel:Other', raw)
