import unittest

import parser
import sync_attempts as attempts


class RetryTests(unittest.TestCase):
    def test_only_transient_or_unknown_failure(self):
        skip = parser.Skip("create", "u", "s", "c", "412 Precondition Failed")
        empty = parser.ParsedRun()
        failed = parser.ParsedRun(errors=["connection reset"])
        self.assertFalse(attempts.should_retry(0, empty, None))
        self.assertFalse(attempts.should_retry(1, parser.ParsedRun(skipped=[skip]), None))
        self.assertFalse(attempts.should_retry(1, failed, "401 Unauthorized"))
        self.assertFalse(attempts.should_retry(-9, failed, None))
        self.assertTrue(attempts.should_retry(1, empty, None))
        self.assertTrue(attempts.should_retry(0, failed, None))
        for reason in ("database is locked", "Unknown error: 503", "429 Too Many Requests",
                       "408 Request Timeout", "Connection aborted", "unexpected exception", "network unreachable"):
            with self.subTest(reason=reason):
                parsed = parser.ParsedRun(errors=[reason], skipped=[skip])
                self.assertTrue(attempts.should_retry(1, parsed, None))

    def test_known_permanent_errors_veto_retry(self):
        for reason in ("Invalid configuration", "401, message='Unauthorized'", "403 Forbidden",
                       "Unknown error: 400, message='Bad Request'", "invalid_grant",
                       "Please run `vdirsyncer discover pair` before synchronization.",
                       'p/c: Storage "s" was completely emptied.', "Permission denied",
                       "p/c: One item changed on both sides.", "storage is read-only",
                       "Pair p does not exist.", "multiple items with the same UID",
                       "certificate verify failed", "Unknown error: Not Found",
                       "Unknown error: Precondition Failed", "Bad Request", "invalid token", "cancelled"):
            with self.subTest(reason=reason):
                parsed = parser.ParsedRun(errors=["other", reason])
                self.assertFalse(attempts.should_retry(1, parsed, None))


class MergeTests(unittest.TestCase):
    def test_combine_by_action_uid_and_destination(self):
        first = parser.parse_sync_output([
            "Syncing p/c", "Copying (uploading) item one to s/c",
            "Deleting item old from s/c", "Copying (updating) item failed to s/c",
            "error: Unknown error occurred for p/c: 412 Precondition Failed",
            "warning: slow", "error: connection reset",
        ])
        second = parser.parse_sync_output([
            "Syncing p/c", "Copying (uploading) item one to s/c",
            "Copying (updating) item one to s/c", "Copying (uploading) item one to t/c",
            "Copying (uploading) item one to s/d", "Copying (updating) item failed to s/c",
            "warning: slow",
        ])
        result = attempts.merge(first, second)
        self.assertEqual(result.counts, {"create": 3, "update": 2, "delete": 1})
        self.assertEqual(result.skipped, [])
        self.assertEqual(result.errors, [])
        self.assertEqual(result.warnings, ["slow"])
        self.assertEqual(result.synced_collections, ["p/c"])
        self.assertEqual(len(first.skipped), 1)

    def test_final_rejections_are_not_successes(self):
        action = parser.Activity("delete", "u", "s", "c", "")
        old = parser.Skip("create", "u", "s", "c", "404")
        new = parser.Skip("delete", "u", "s", "c", "412")
        first = parser.ParsedRun(activities=[action], skipped=[old], errors=["first"])
        second = parser.ParsedRun(skipped=[old, new], errors=["last"])
        result = attempts.merge(first, second)
        self.assertEqual(result.activities, [])
        self.assertEqual(result.skipped, [old, new])
        self.assertEqual(result.errors, ["last"])


class SanitizeTests(unittest.TestCase):
    def test_guard_flag_preserves_http_status_and_uid_but_not_secrets(self):
        for flag in ('0', '1'):
            with self.subTest(flag=flag):
                env = {'CACS_GUARD_MIRROR': flag, 'CACS_GUARD_SECRET': 'private'}
                lines = ['error: p/c: 401', 'Copying (uploading) item uid101 to s/c']
                self.assertEqual([attempts.sanitize(line, env) for line in lines], lines)
                self.assertNotIn('private', attempts.sanitize('error: private', env))
                env['PASSWORD'] = flag
                self.assertNotIn(flag, attempts.sanitize('error: ' + flag, env))

    def test_debug_is_allowlisted_even_for_continuations(self):
        for line in ("debug: BEGIN:VCALENDAR", "debug: SUMMARY:Private",
                     "debug:   Private", "debug: Private", "Private",
                     "debug: b'BEGIN:VCARD\\r\\nFN:Private'", "debug: token: {'id': 'Private'}",
                     "debug: <calendar-data>Private", "debug: Copying (updating) item Private to s/c",
                     "DEBUG: Private", " PHOTOPrivate", "item1.EMAIL;TYPE=HOME:Private",
                     "error: Invalid item: BEGIN:VCALENDAR\\r\\nSUMMARY:Private",
                     "warning: bad value FN:Private", "error: <d:error>Private</d:error>",
                     "warning: invalid property DTSTART;TZID=Private",
                     "error: UID:Private", "error: ATTACH;FMTTYPE=Private",
                     "error: bad address item1.TEL;TYPE=Private",
                     "debug: PUT https://user:Private@host/Private.ics?x=Private"):
            with self.subTest(line=line):
                clean = attempts.sanitize(line, {})
                self.assertNotIn("Private", clean)
                self.assertIsNone(parser.parse_sync_line(clean))

    def test_credentials_hidden_in_errors(self):
        for body in ("Authorization: Basic Private==", "{'Authorization': 'Bearer Private'}",
                     "Cookie: sid=Private", "Set-Cookie: Private", "Bearer Private+/==",
                     "{'client_secret': 'two words Private'}", '"refresh_token":"Private"',
                     "https://me:Private@example.org/path?code=Private", "token=Private",
                     "client_id=Private", "access_token=Private", "password='a Private'",
                     "failed with Private", "failed with p%40ss%2Fword"):
            with self.subTest(body=body):
                line = 'error: Unknown error occurred for p/c: 401, message=\'Unauthorized\', ' + body
                clean = attempts.sanitize(line, {"KEY": "p@ss/word", "EMPTY": "",
                                                 "OTHER": "Private" if body.startswith("failed") else ""})
                self.assertIn("401, message='Unauthorized'", clean)
                self.assertNotIn("Private", clean)
                self.assertNotIn("p%40ss", clean)

    def test_diagnostics_and_parser_protocol(self):
        lines = ['-c /config/vdirsyncer.conf sync p__one', 'store:', '  - "me@example.org" ("My calendar")', 'Syncing p/c',
                 'Copying (uploading) item abc@host to store/c', 'Deleting item other from store/c',
                 'error: Please run `vdirsyncer discover p` before synchronization.',
                 'error: p/c: Storage "s" was completely emptied.',
                 'error: Unknown error occurred for p/c: database is locked',
                 'debug: 412', 'debug:   File "/lib/vdirsyncer/http.py", line 181, in request']
        self.assertEqual([attempts.sanitize(line, {}) for line in lines], lines)
        for suffix in (".ics", ".vcf"):
            clean = attempts.sanitize("debug: PUT https://host/item" + suffix, {})
            self.assertIn(" PUT ", clean)
            self.assertIn(suffix, clean)

    def test_collection_named_like_property_and_failed_write(self):
        raw = ["Syncing p/n", "Copying (uploading) item ok to s/n",
               "Copying (uploading) item uncertain to s/n", "debug: PUT https://x/u.ics",
               "debug: SUMMARY:Private", "debug: 503",
               "error: Unknown error occurred for p/n: 503, message='Unavailable'",
               "error: Use `-vdebug` to see the full traceback."]
        first = parser.parse_sync_output([attempts.sanitize(line, {}) for line in raw])
        self.assertIn("503", str(first.errors))
        result = attempts.merge(first, parser.ParsedRun())
        self.assertEqual([a.ident for a in result.activities], ["ok"])
        self.assertEqual(result.errors, [])

    def test_sensitive_url_before_login_rejection(self):
        clean = attempts.sanitize("error: https://host/Private: 401 Unauthorized", {})
        self.assertNotIn("Private", clean)
        self.assertIn("401 Unauthorized", clean)
