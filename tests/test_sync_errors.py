import unittest
import parser


class ItemErrors(unittest.TestCase):
    def test_network_failure_is_not_skip(self):
        for reason in ('503 Service Unavailable', 'Connection reset', '401 Unauthorized'):
            with self.subTest(reason=reason):
                result = parser.parse_sync_output(['Copying (uploading) item abc to dest/work',
                    'error: Unknown error occurred for p/work: ' + reason])
                self.assertEqual(result.errors, [reason])
                self.assertFalse(result.skipped)
                self.assertFalse(result.activities)

    def test_unconfirmed_action_not_counted(self):
        result = parser.parse_sync_output(['Copying (uploading) item abc to dest/work',
                                          'Deleting item def from dest/work',
                                          'error: Connection reset'])
        self.assertEqual([a.ident for a in result.activities], ['abc'])

    def test_rejected_item_stays_a_skip(self):
        for code in ('404 Not Found', '412 Precondition Failed'):
            result = parser.parse_sync_output(['Copying (uploading) item abc to dest/work',
                'error: Unknown error occurred for p/work: ' + code])
            self.assertEqual([s.reason for s in result.skipped], [code])
            self.assertFalse(result.errors)
