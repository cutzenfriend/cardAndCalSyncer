import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch
import test_stop


COPY = "Copying (uploading) item event1 to target/one"
UPDATE = "Copying (updating) item event1 to target/one"
FAIL = (1, ["error: Connection timed out"])
AUTH = (1, ["error: Unknown error occurred for p/one: 401, message='Unauthorized'"])


class SyncResult(unittest.IsolatedAsyncioTestCase):
    setUp = test_stop.StopTests.setUp

    async def sync(self, *answers, name='one'):
        self.r._exec = AsyncMock(side_effect=answers)
        result = await self.r.run_sync('p', name, 'manual')
        self.assertEqual(self.r._exec.await_count, len(answers))
        return result

    async def test_retry_success(self):
        res = await self.sync((1, [COPY, 'error: Connection timed out']), (0, [COPY, UPDATE]))
        self.assertEqual(res['status'], 'success_retry')
        self.assertEqual(res['counts'], dict(create=1, update=1, delete=0))
        row = self.r.db.get_run(res['run_id'])
        self.assertEqual((row['rc'],row['n_errors']), (0,0))
        for text in ['INFO rc=1', 'DEBUG rc=0', 'Connection timed out']:
            self.assertIn(text, row['log'])
        self.notify.assert_not_called()

    async def test_both_fail_final_reason_and_auth_block(self):
        res = await self.sync(FAIL, AUTH)
        self.assertEqual(res['status'], 'failed')
        self.assertIn('401', str(res['errors']))
        self.assertIsNotNone(self.r.blocked_until('p__one'))
        self.notify.assert_called_once()
        self.assertIn('401', str(self.notify.call_args))

    async def test_verbose_retry_preserves_both_summaries(self):
        self.r.store.save({'housekeeping': {'run_log_kb': 16}})
        result = await self.sync((1, ['a'*30000, 'error: Connection reset']), (0, ['b'*30000]))
        log = self.r.db.get_run(result['run_id'])['log']
        for part in ('INFO rc=1', 'Connection reset', 'DEBUG rc=0'):
            self.assertIn(part, log[:9000])

    async def test_no_retry(self):
        for answer in [(0, []), AUTH, (1, ['error: 403 Forbidden']),
                       (1, [COPY, 'error: Unknown error occurred for p/one: 412 Precondition Failed'])]:
            with self.subTest(answer=answer):
                await self.sync(answer)

    async def test_skip_only_explains_regular_vdirsyncer_failure(self):
        lines = [COPY, 'error: Unknown error occurred for p/one: 412 Precondition Failed']
        for rc in (1, -15, 130, 7):
            with self.subTest(rc=rc):
                result = await self.sync((rc, lines.copy()))
                self.assertEqual(result['skipped'], 1)
                self.assertEqual(result['status'], 'success' if rc == 1 else 'failed')
                self.assertEqual(result['rc'], rc)

    async def test_nonzero_retry_cannot_hide_behind_earlier_skip(self):
        res = await self.sync((1,[COPY, 'error: Unknown error occurred for p/one: 404 Not Found',
                                   'error: Connection timed out']), (7, []))
        self.assertEqual((res['status'], res['rc']), ('failed', 7))
        self.notify.assert_called_once()

    async def test_one_incident_per_mapping(self):
        await self.sync(FAIL, FAIL)
        await self.sync((0, []), name='two')
        await self.sync(FAIL, FAIL)
        self.notify.assert_called_once()
        await self.sync(FAIL, (0, []))
        self.assertEqual([k.kwargs['kind'] for k in self.notify.call_args_list], ['failure', 'success'])

    async def test_partial_does_not_close_incident(self):
        await self.sync(FAIL, FAIL)
        await self.sync((1,[COPY, 'error: Unknown error occurred for p/one: 412 Precondition Failed']))
        self.notify.assert_called_once()
        await self.sync((0, []))
        self.assertEqual(self.notify.call_count, 2)

    async def test_reminder_without_sync(self):
        import incidents
        await self.sync(FAIL, FAIL)
        self.notify.reset_mock()
        original = incidents.remind
        def tick(path, cfg):
            original(path, cfg, now=__import__('time').time() + 7 * 3600)
        with patch.object(incidents, 'remind', tick), patch.object(
                self.main, 'asyncio', Mock(sleep=AsyncMock(side_effect=asyncio.CancelledError))):
            with self.assertRaises(asyncio.CancelledError):
                await self.main._reminder_scheduler()
        self.notify.assert_called_once()
        self.assertEqual(self.r._exec.await_count, 2)

    async def test_batch_isolated_outcomes(self):
        self.r._exec = AsyncMock(side_effect=[FAIL, FAIL, (0, [])])
        self.assertEqual((await self.r.run_sync('p'))['status'], 'failed')
        self.notify.assert_called_once()
        self.r._exec = AsyncMock(side_effect=[FAIL, (0, []), (0, [])])
        self.assertEqual((await self.r.run_sync('p'))['status'], 'success_retry')
        self.assertEqual(self.notify.call_count, 2)
        self.assertEqual(self.notify.call_args.kwargs['kind'], 'success')

    async def test_reminder_interval(self):
        self.assertEqual(self.r.store.get()['alerts']['reminder_hours'], 6)
        for hours in [0, -1, 1.5, 'abc', True]:
            with self.assertRaises(self.main.HTTPException):
                await self.main.api_save_config(Mock(json=AsyncMock(return_value={
                    'alerts': {'reminder_hours': hours}})), 'local')
        await self.main.api_save_config(Mock(json=AsyncMock(return_value={
            'alerts': {'reminder_hours': 2}})), 'local')
        self.assertEqual(self.r.store.get()['alerts']['reminder_hours'], 2)

    async def test_rolling_log_is_sanitized(self):
        import runner
        from pathlib import Path
        value = 'DUMMY_sensitive_marker'
        _, lines = await self.r._exec(['/usr/bin/printf', '%s\\n', 'error: '+value,
                                       'Authorization: Basic '+value], {'TEST_CREDENTIAL':value}, 42)
        self.assertNotIn(value, str(lines))
        self.assertNotIn(value, Path(runner.ROLLING_LOG).read_text())