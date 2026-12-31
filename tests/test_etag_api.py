import json
import unittest
from unittest.mock import Mock, AsyncMock

import test_stop


class ReviewRoutes(unittest.IsolatedAsyncioTestCase):
    setUp = test_stop.StopTests.setUp

    def test_legacy_requires_separate_boolean_at_confirmation(self):
        from dup_api import validate
        cfg = {'pairs': {'p': {'service': 'contacts'}}}
        data = dict(pair='p', collection='one', id='a'*64, mode='accept', confirm_legacy=True)
        with self.assertRaises(ValueError):
            validate(cfg, 'etag_preview', data)
        data.update(token='b'*64, confirm=True)
        validate(cfg, 'etag_resolve', data)
        for value in (1, 'true', False, None):
            with self.assertRaises(ValueError):
                validate(cfg, 'etag_resolve', dict(data, confirm_legacy=value))

    async def test_only_confirmed_mapping_review_with_exclusive_reservation(self):
        cfg = self.r.store.get()
        cfg['pairs']['p']['service'] = 'contacts'
        self.r.store.save(cfg)
        api = self.r.duplicates
        service = api.service = Mock()
        scopes = [('p', 'one'), ('backup', 'copy')]
        service.targets.return_value = scopes
        service.blocked.return_value = False

        async def respond(cfg, action, data):
            self.assertEqual(api.active, set(scopes))
            return {'summary': action}

        service.call = AsyncMock(side_effect=respond)
        data = dict(pair='p', collection='one', id='a' * 64, mode='winner')
        for action in ('etag_preview', 'etag_resolve'):
            if action == 'etag_resolve':
                with self.assertRaises(ValueError):
                    await api.run(action, data)
                data.update(token='b' * 64, confirm=True)
            req = Mock(headers={'content-type': 'application/json'}, json=AsyncMock(return_value=data))
            result = await self.main.duplicates_action(action, req, 'local')
            self.assertEqual(json.loads(result.body), {'summary': action})
            for extra in ({'mode': 'force'}, {'winner': 'icloud'}, {'id': 'bad'}):
                with self.assertRaises(ValueError):
                    await api.run(action, data | extra)
            service.blocked.side_effect = lambda pair, short: pair == 'backup'
            with self.assertRaisesRegex(ValueError, 'duplicate'):
                await api.run(action, data)
            service.blocked.side_effect = None
        self.assertEqual(service.call.await_count, 2)
