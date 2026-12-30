import asyncio
import os
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock


class StopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = tmp.name
        with patch.dict(os.environ, CACS_DATA=path, CACS_LOG=path+'/log'):
            fresh = "main" not in sys.modules
            import main, runner
            if fresh:
                unittest.addModuleCleanup(main.db._conn.close)
        self.main = main
        db = main.Database(path+'/runs.db')
        self.addCleanup(db._conn.close)
        store = main.ConfigStore(path+'/config.json')
        store.save(dict(sync_enabled=True, interval_seconds=60, accounts={'a':{},'b':{}},
                        pairs={'p':dict(a='a',b='b',collections=[['one','a','b'],['two','c','d']])},
                        alerts={'apprise_urls':['local']}))
        self.r = runner.Runner(db, store)
        self.notify = Mock()
        for obj, attrs in [(main, dict(store=store, db=db, runner=self.r)),
                           (runner, dict(CONFIG_FILE=path+'/sync.conf', ROLLING_LOG=path+'/log')),
                           (runner.alerts, dict(notify=self.notify))]:
            self.enterContext(patch.multiple(obj, **attrs))

    async def test_scheduler_stops_only_current_mapping(self):
        waits, resume, started = asyncio.Queue(), asyncio.Event(), asyncio.Queue()
        calls = []
        async def sleep(seconds):
            if seconds != 5:
                waits.put_nowait(seconds)
                await resume.wait()
                resume.clear()
        async def execute(cmd, *args):
            calls.append(cmd[-1])
            if cmd[-1] == 'p__one' and calls.count('p__one') <= 2:
                started.put_nowait(True)
                await asyncio.Event().wait()
            return 0, []
        self.r._exec = execute
        with patch.object(self.main, 'asyncio', Mock(sleep=sleep)):
            task = asyncio.create_task(self.main._scheduler())
            try:
                for n in (1, 2):
                    await asyncio.wait_for(started.get(), 1)
                    self.assertTrue(self.r.cancel())
                    await asyncio.sleep(.01)
                    self.assertFalse(task.done(), 'Stop cancelled the scheduler')
                    self.assertEqual(await asyncio.wait_for(waits.get(), 20), 60)
                    self.assertEqual(calls, ['p__one','p__two'] * n)
                    row = self.r.db.get_run(2*n-1)
                    self.assertEqual(row['status'], 'cancelled')
                    self.assertTrue(row['finished_at'])
                    self.assertFalse(self.r.busy)
                    resume.set()
                self.assertEqual(await asyncio.wait_for(waits.get(), 20), 60)
                self.assertEqual(self.r.db.get_run(5)['status'], 'success')
                self.notify.assert_not_called()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_stop_during_debug_reaps_child(self):
        spawn = asyncio.create_subprocess_exec
        ready = asyncio.Event()
        async def local(*cmd, **kw):
            if 'DEBUG' in cmd:
                self.proc = await spawn('/bin/sleep', '20', **kw)
                ready.set()
                return self.proc
            return await spawn('/bin/false', **kw)
        with patch.object(asyncio, 'create_subprocess_exec', local):
            task = asyncio.create_task(self.r.run_sync('p','one','manual'))
            await asyncio.wait_for(ready.wait(), 2)
            self.assertTrue(self.r.cancel())
            result = await asyncio.wait_for(task, 2)
            self.assertIsNotNone(self.proc.returncode)
            self.assertEqual(result['status'], 'cancelled')
            self.notify.assert_not_called()

    async def test_stop_preserves_previous_failure(self):
        async def fail(*args):
            return 1, []
        self.r._exec = fail
        await self.r.run_sync('p', 'one')
        self.notify.reset_mock()
        ready = asyncio.Event()
        async def block(*args):
            ready.set()
            await asyncio.Event().wait()
        self.r._exec = block
        task = asyncio.create_task(self.r.run_sync('p', 'one'))
        await asyncio.wait_for(ready.wait(), 3)
        self.assertTrue((await self.main.api_cancel('local'))['cancelled'])
        await task
        self.notify.assert_not_called()
        async def succeed(*args):
            return 0, []
        self.r._exec = succeed
        await self.r.run_sync('p', 'one')
        self.notify.assert_called_once()
        self.assertEqual(self.notify.call_args.kwargs['kind'], 'success')

    async def test_shutdown_propagates(self):
        ready = asyncio.Event()
        async def block(*args):
            ready.set()
            await asyncio.Event().wait()
        self.r._exec = block
        task = asyncio.create_task(self.r.run_sync_all())
        await asyncio.wait_for(ready.wait(), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(self.r.db.get_run(1)['status'], 'cancelled')
        self.assertEqual(len(self.r.db.list_runs()), 1)
        self.assertFalse(self.r.busy)