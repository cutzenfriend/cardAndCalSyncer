import asyncio
import unittest
from unittest.mock import Mock, AsyncMock

import test_stop


class DuplicateRoutes(unittest.IsolatedAsyncioTestCase):
    setUp = test_stop.StopTests.setUp

    async def test_reservation_excludes_only_affected_writers(self):
        api = getattr(self.r, 'duplicates', None)
        self.assertIsNotNone(api)
        service = api.service = Mock()
        service.targets.return_value = [('p', 'one')]
        service.blocked.return_value = False
        service.holds.return_value = []
        started = asyncio.Event()
        async def hold(*args):
            started.set()
            await asyncio.Event().wait()
        service.call = hold
        worker = asyncio.create_task(api.run('apply', dict(confirm=True, token='x')))
        try:
            await asyncio.wait_for(started.wait(), 1)
            self.assertIsNone(self.r.write_hold('p', 'two'))
            self.assertEqual((await self.r.run_sync('p', 'one'))['status'], 'skipped')
            self.assertTrue(self.r.write_hold('p', None))
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                await self.r.clear('p', 'a', 0, True)
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                await self.r.fix_uids('p', 'a', 'one', 50, True)
            with self.assertRaises(self.main.HTTPException):
                await self.main.api_del_pair('p', 'local')
        finally:
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker
        self.assertIsNone(self.r.write_hold('p', 'one'))
        service.blocked.return_value = True
        self.assertTrue(self.r.write_hold('p', 'one'))

    async def test_release_routes_reserve_all_targets(self):
        import json
        cfg = self.r.store.get()
        cfg['pairs']['p']['service'] = 'contacts'
        self.r.store.save(cfg)
        api = self.r.duplicates
        service = api.service = Mock()
        targets = {('p', 'one'), ('backup', 'copy')}
        service.targets.return_value = targets
        service.blocked.return_value = False
        async def respond(cfg, action, data):
            self.assertEqual(api.active, targets)
            self.assertTrue(self.r.write_hold('backup', 'copy'))
            return {'summary': action}
        service.call = AsyncMock(side_effect=respond)
        data = dict(pair='p', collection='one', id='a' * 64)
        for action in ('release_preview', 'release'):
            if action == 'release':
                data.update(token='b' * 64, confirm=True)
            req = Mock(headers={'content-type': 'application/json'}, json=AsyncMock(return_value=data))
            try:
                result = await self.main.duplicates_action(action, req, 'local')
            except self.main.HTTPException as exc:
                self.fail(exc.detail)
            self.assertEqual(json.loads(result.body), {'summary': action})
            self.assertFalse(api.active)
            async with self.r._lock:
                with self.assertRaisesRegex(ValueError, 'running'):
                    await api.run(action, data)


            service.blocked.side_effect = lambda pair, short: pair == 'backup'
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                await api.run(action, data)
            service.blocked.side_effect = None
        self.assertEqual(service.call.await_count, 2)

    async def test_release_requires_one_link_and_strict_confirmation(self):
        api = self.r.duplicates
        service = api.service = Mock()
        service.targets.return_value = [('p', 'one')]
        service.blocked.return_value = False
        service.call = AsyncMock()
        link = dict(pair='p', collection='one', id='a' * 64)
        with self.assertRaises(ValueError):  # calendar
            await api.run('release_preview', link)
        cfg = self.r.store.get()
        cfg['pairs']['p']['service'] = 'contacts'
        self.r.store.save(cfg)
        for action in ('release_preview', 'release'):
            data = link if action == 'release_preview' else dict(link, token='b' * 64, confirm=True)
            invalid = [dict(collection='..'), dict(ids=[]), dict(pair='unknown')]
            for key in ('id', 'token') if action == 'release' else ('id',):
                invalid.extend({key: value} for value in (None, [], 'A'*64, '0'*63, 'g'*64, '1'*65))
            if action == 'release':
                invalid.extend(dict(confirm=value) for value in (False, None, 'true', 1))
            for change in invalid:
                with self.subTest(action=action, change=change), self.assertRaises(ValueError):
                    await api.run(action, data | change)
        service.targets.assert_not_called()
        service.call.assert_not_awaited()


    async def test_confirmation_and_audit(self):
        api = self.r.duplicates
        service = api.service = Mock()
        service.targets.return_value = [('p', 'one')]
        service.blocked.return_value = False
        service.call = AsyncMock(return_value={'message': 'done'})
        for action in ['apply', 'restore', 'resume']:
            for invalid in [False, 'true', 1, None]:
                with self.assertRaises(ValueError):
                    await api.run(action, {'token': 'x', 'confirm': invalid})
        service.call.assert_not_awaited()
        await api.run('apply', {'token':'x','confirm':True})
        self.assertEqual(self.notify.call_args.kwargs['kind'], 'success')
        service.call.side_effect = OSError('private')
        with self.assertRaises(OSError):
            await api.run('resume', {'token':'x','confirm':True})
        self.assertEqual(self.notify.call_args.kwargs['kind'], 'failure')
        self.assertNotIn('private', str(self.notify.call_args))

    async def test_authenticated_endpoints(self):
        import json
        from starlette.requests import Request
        routes = {route.path: route for route in self.main.app.routes}
        for path in ['/api/duplicates/{action}', '/api/duplicates/download/{token}', '/duplicates']:
            self.assertIn(path, routes)
            guard = routes[path].dependant.dependencies[0].call
            self.assertIs(guard, self.main.require_api if path.startswith('/api') else self.main.require_page)
        post = routes['/api/duplicates/{action}'].endpoint
        service = self.r.duplicates.service = Mock()
        service.call = AsyncMock(return_value={'items': []})
        def request(mime='application/json', origin='same-origin'):
            return Request({'type':'http','headers':[(b'content-type',mime.encode()),
                           (b'sec-fetch-site',origin.encode())]},
                           AsyncMock(return_value={'type':'http.request','body':b'{}'}))
        for req, action in [(request('text/plain'),'history'),(request(origin='cross-site'),'pin'),
                            (request(),'__class__'),(request(),'restore')]:
            with self.assertRaises(self.main.HTTPException):
                await post(action, req, 'local')
        service.call.assert_not_awaited()
        result = await post('history', request(), 'local')
        self.assertEqual(json.loads(result.body), {'items': []})
        self.assertIn('no-store', result.headers['cache-control'])

    async def test_reservation_prevents_rebinding_and_is_visible(self):
        api = self.r.duplicates
        api.active = {('p', 'one')}
        with self.assertRaises(self.main.HTTPException):
            await self.main.google_finish(Mock(json=AsyncMock(return_value={'account':'a'})), 'local')
        cfg = self.r.store.get()
        cfg['accounts']['a'] = {'kind':'google'}
        self.r.store.save(cfg)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            await self.main._google_complete(None, 'a', 'not-used')
        result = await self.r.discover('p', False)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(self.main._status_payload()['duplicate_blocks'], ['p · one'])
        api.active = set()
        api.service = Mock()
        api.service.holds.return_value = [{'pair':'p','collection':'two'}]
        self.assertEqual(self.main._status_payload()['duplicate_blocks'], ['p · two'])

    async def test_credential_rotation_during_hold_only(self):
        api = self.r.duplicates
        api.service = Mock()
        api.service.blocked.return_value = True
        req = Mock(json=AsyncMock(return_value={'id':'a','password':str(id(self))}))
        await self.main.api_save_account(req, 'local')
        api.active = {('p','one')}
        with self.assertRaises(self.main.HTTPException):
            await self.main.api_save_account(req, 'local')
        api.active.clear()
        req.json.return_value['username'] = 'another'
        with self.assertRaises(self.main.HTTPException):
            await self.main.api_save_account(req, 'local')

    async def test_oauth_must_match_held_address_book(self):
        import json
        from unittest.mock import patch
        from test_dup_core import TestService, card
        from vdirsyncer.storage.google import GoogleContactsStorage

        case = TestService()
        self.addCleanup(case.doCleanups)
        case.setUp()
        api = self.r.duplicates
        api.service = case.s
        acc = case.cfg['accounts']['g']
        acc.update(client_id='test', client_secret='test')
        self.enterContext(patch.object(self.r.store, 'get', return_value=case.cfg))
        path = case.status / 'p.collections'
        cache = json.loads(path.read_text())
        url = 'https://www.googleapis.com/carddav/v1/principals/test/lists/b/'
        other = url.replace('/test/', '/other/')

        def set_url(value):
            cache['collections'][0][1][1]['url'] = value
            path.write_text(json.dumps(cache))

        set_url(url)
        case.a.insert(card('2'))
        token = (await case.preview())['token']
        with patch.object(case.a, 'delete', side_effect=TimeoutError), self.assertRaises(ValueError):
            await case.request('apply', token=token)
        self.assertTrue(api.holds())

        async def verify(candidate, change=lambda: None):
            async def discover(**kwargs):
                await asyncio.sleep(0)
                change()
                yield dict(url=candidate, collection='b')
            with patch.object(GoogleContactsStorage, 'discover', discover):
                await api.verify_google('g', acc, {'access_token':'test'})

        (case.root / 'acc_g_card.token').unlink()
        await verify(url)
        with self.assertRaises(ValueError):
            await verify(other)
        with self.subTest('changed during discovery'), self.assertRaises(ValueError):
            await verify(url, lambda: set_url(other))
        with self.subTest('cache and candidate agree on wrong principal'), self.assertRaises(ValueError):
            await verify(other)
        set_url(url)
        with case.s.db() as db:
            db.execute("""INSERT INTO jobs SELECT 'second',pair,collection,kind,created,status,pinned,
                        json_set(payload,'$.binding','v9:unknown'),progress,checksum FROM jobs""")
        with self.subTest('second job on same mapping'), self.assertRaises(ValueError):
            await verify(url)
        with case.s.db() as db:
            db.execute("UPDATE jobs SET payload=json_set(payload,'$.targets',json('[]'))")
        with self.subTest('empty targets must not hide open jobs'), self.assertRaises(ValueError):
            await verify(other)

    async def test_linked_clear_blocks_duplicate_writes(self):
        api = self.r.duplicates
        service = api.service = Mock()
        service.call = AsyncMock(return_value={})
        service.targets.return_value = [('p','one')]
        self.r.linked_hold = Mock(return_value='unfinished Clear')
        with self.assertRaisesRegex(ValueError, 'Clear'):
            await api.run('apply', dict(confirm=True, token='x'))
        service.call.assert_not_awaited()

    async def test_invalid_operation_cannot_reach_provider(self):
        api = self.r.duplicates
        service = api.service = Mock()
        service.call = AsyncMock(return_value={})
        service.targets.return_value = [('p','one')]
        for action, data in [
            ('restore_preview', {'token':'x','ids':None}),
            ('restore_preview', {'token':'x'}),
            ('restore_preview', {'token':'x','ids':['']}),
            ('apply', {'token':'../other','confirm':True}),
            ('protect', {'pair':'p','collection':'one','id':'x','protected':'false'}),
            ('pin', {'token':'x','pinned':1}),
            ('retention', {'days':True}),
            ('scan', {'pair':'../p','collection':'one'}),
            ('scan', {'pair':'p','collection':'one'}),  # calendar
        ]:
            with self.subTest(action=action, data=data), self.assertRaises(ValueError):
                await api.run(action,data)
        service.call.assert_not_awaited()
