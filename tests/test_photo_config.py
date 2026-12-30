"""Offline photo policy tests with the actual configuration routes."""
import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from importlib.util import find_spec
import test_stop


@unittest.skipUnless(find_spec("httpx"), "FastAPI TestClient requires httpx")
class PhotoConfig(unittest.TestCase):
    def setUp(self):
        from fastapi.testclient import TestClient
        test_stop.StopTests.setUp(self)
        self.body = dict(a="a", b="b", name="Friends", service="contacts",
                         collections=[["one", "a", "b"], ["two", "c", "d", "a_to_b", "a wins"]])
        self.r.store.save(dict(sync_enabled=False, accounts={"a": {"kind": "icloud"},
                                                           "b": {"kind": "google"}},
                               pairs={"p": self.body.copy()}))
        self.r.discover = AsyncMock(return_value={"a": {"collections": []}, "b": {"collections": []}})
        self.client = TestClient(self.main.app)
        self.addCleanup(self.client.close)
        self.assertIn(self.client.get("/api/config").status_code, (401, 403))
        self.enterContext(patch.dict(self.main.app.dependency_overrides, {
            self.main.require_api: lambda: "test", self.main.require_page: lambda: "test"}))

    def save(self, **changes):
        return self.client.post("/api/pairs", json=dict(self.body, id="p", **changes))

    def test_browser_both_save_paths_and_scope(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("optional Playwright browser tests")
        errors = []

        def forward(route):
            req = route.request
            if not req.url.startswith("http://testserver/"):
                return route.abort()
            response = self.client.request(req.method, req.url, content=req.post_data_buffer,
                                           headers=req.headers, follow_redirects=False)
            if response.is_error:
                errors.append((req.url, response.status_code))
            route.fulfill(status=response.status_code, body=response.content,
                          content_type=response.headers.get("content-type"))

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(service_workers="block")
            page.set_default_timeout(4000)
            page.route("**/*", forward)
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.goto("http://testserver/config")
            photos = page.get_by_label("Contact photos", exact=True)
            self.assertTrue(photos.is_visible(), errors)
            self.assertEqual(photos.input_value(), "sync")
            self.assertIn("One-way backups", page.locator("#pair-p").inner_text())
            photos.select_option("local")
            page.get_by_text("Save pair", exact=True).click()
            page.get_by_text("Pair saved", exact=True).wait_for()
            page.reload()
            self.assertEqual(photos.input_value(), "local")
            self.r.discover.assert_not_called()
            photos.select_option("sync")
            page.get_by_text("Load collections", exact=True).click()
            page.get_by_text("Found 0 on A, 0 on B.").wait_for()
            self.assertEqual(self.r.store.get()["pairs"]["p"]["photo_policy"], "sync")
            self.r.discover.assert_awaited_once()
            direction = page.get_by_label("Direction", exact=True).first
            direction.select_option("a_to_b")
            self.assertFalse(photos.is_visible())
            direction.select_option("both")
            self.assertTrue(photos.is_visible())
            page.get_by_label("Pair type").select_option("calendar")
            self.assertFalse(photos.is_visible())
            browser.close()
        self.assertEqual(errors, [])

    def test_local_blocks_direct_and_runner_upload_probes(self):
        import diagnose
        import test_dup_core as books
        fixture = books.TestService()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.cfg['pairs']['p']['photo_policy'] = 'local'
        self.r.store.save(fixture.cfg)
        fixture.a.insert(books.card('1', 'PHOTO;ENCODING=b:YQ==\r\n'))
        fixture.b.upload = AsyncMock(side_effect=AssertionError('unexpected probe upload'))
        direct = asyncio.run(diagnose.probe_target(self.r.store, 'p', 'c'))
        result = asyncio.run(self.r.diagnose('p', 'c'))
        fixture.b.upload.assert_not_called()
        self.assertIn('photo', direct['error'].lower())
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['reason'], direct['error'])

    def test_local_rejects_incompatible_account_kind(self):
        self.assertEqual(self.save(photo_policy='local', register=False).status_code, 200)
        before = self.r.store.get()
        for account in ('a', 'b'):
            with self.subTest(account=account):
                response = self.client.post('/api/accounts', json={'id': account, 'kind': 'caldav'})
                self.assertEqual(response.status_code, 409)
                self.assertEqual(self.r.store.get(), before)
        self.r._exec = AsyncMock(return_value=(0, []))
        result = asyncio.run(self.r.run_sync('p', 'one', 'manual'))
        self.assertEqual(result['status'], 'success')
        command, env, _ = self.r._exec.await_args.args
        self.assertTrue(command[1].endswith('contact_guard.py'))
        self.assertEqual(env['CACS_GUARD_PHOTO_POLICY'], 'local')

    def test_local_runner_rejects_stale_account_kind_but_preserves_mirror(self):
        self.assertEqual(self.save(photo_policy='local', register=False).status_code, 200)
        self.r.store.save({'accounts': {'a': {'kind': 'caldav'}}})
        self.r._exec = AsyncMock(return_value=(0, []))
        result = asyncio.run(self.r.run_sync('p', 'one', 'manual'))
        self.r._exec.assert_not_awaited()
        self.assertEqual(result['status'], 'failed')
        mirror = asyncio.run(self.r.run_sync('p', 'two', 'manual'))
        self.assertEqual(mirror['status'], 'success')
        self.r._exec.assert_awaited_once()
        self.assertNotIn('CACS_GUARD_PHOTO_POLICY', self.r._exec.await_args.args[1])

    def test_local_runner_rejects_stale_service(self):
        self.assertEqual(self.save(photo_policy='local', register=False).status_code, 200)
        self.r.store.save({'pairs': {'p': {'service': 'calendar'}}})
        self.r._exec = AsyncMock(return_value=(0, []))
        result = asyncio.run(self.r.run_sync('p', 'one', 'manual'))
        self.r._exec.assert_not_awaited()
        self.assertEqual(result['status'], 'failed')

    def test_running_operation_blocks_policy_change(self):
        before = self.r.store.get()
        self.r.busy = True
        self.assertEqual(self.save(photo_policy="local", register=False).status_code, 409)
        self.assertEqual(self.r.store.get(), before)

    def test_only_supported_policy_and_mapping_combinations(self):
        before = self.r.store.get()
        for fields in [dict(photo_policy=v) for v in (None, False, [], "ignore")] + [
            dict(photo_policy="local", service="calendar"),
            dict(photo_policy="local", collections=self.body["collections"][1:]),
        ]:
            with self.subTest(fields=fields):
                self.assertEqual(self.save(**fields).status_code, 400)
                self.assertEqual(self.r.store.get(), before)
        self.r.store.save(dict(accounts={"a": {"kind": "caldav"}}))
        self.assertEqual(self.save(photo_policy="local").status_code, 400)

    def test_change_without_registration_or_old_client_reset(self):
        response = self.save(photo_policy="local")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["config"]["pairs"]["p"].get("photo_policy"), "local")
        self.r.discover.assert_not_called()
        self.assertEqual(self.save(register=False).status_code, 200)
        reopened = self.main.ConfigStore(self.r.store.path)
        self.assertEqual(reopened.get()["pairs"]["p"]["photo_policy"], "local")