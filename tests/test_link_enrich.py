import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

import enrich
import test_uid_links as fixtures
from db import Database
from test_dup_core import card


class LinkEnrich(unittest.IsolatedAsyncioTestCase):
    restart = fixtures.Integration.restart
    scan = fixtures.Integration.scan
    request = fixtures.Integration.request
    proposal = fixtures.Integration.proposal

    def setUp(self):
        fixtures.Integration.setUp(self)
        self.db = Database(str(self.root / 'activities.db'))
        self.addCleanup(self.db._conn.close)
        self.store = Mock(get=Mock(return_value=self.cfg))
        self.run = self.db.start_run('sync', 'p', 'manual', '2026-01-01', 'c')

    async def link(self, reverse=False):
        if reverse:
            pair = self.cfg['pairs']['p']
            pair.update(a='g', b='i', collections=[['c', 'b', 'a']])
            cache = self.status / 'p.collections'
            data = json.loads(cache.read_text())
            data['collections'][0][1].reverse()
            cache.write_text(json.dumps(data))
        plan = await self.proposal(confirm_link=True)
        await self.request('apply', token=plan['token'])
        self.b.insert(card('g', name='Linked'))

    async def check_missing_title(self, reverse):
        await self.link(reverse)
        self.restart()
        self.a.clear()
        self.b.insert(card('other', name='Unrelated'))
        self.activity('other')
        self.activity('i', title='Existing')
        for count, mode in enumerate(('missing', 'blank'), start=1):
            with self.subTest(mode=mode):
                if mode == 'blank':
                    self.a.insert(card('i', name=''))
                self.activity('i')
                result = await enrich.resolve(self.store, self.db, 'p', 'c')
                self.assertEqual(result, {'resolved': 1, 'errors': []})
                rows = self.db.run_activities(self.run)
                self.assertCountEqual([(r['ident'], r['title']) for r in rows],
                                      [('other', None), ('i', 'Existing')] + [('i', 'Linked')] * count)
                again = await enrich.resolve(self.store, self.db, 'p', 'c')
                self.assertEqual(again['resolved'], 0)

    async def test_missing_title_icloud_first(self):
        await self.check_missing_title(False)

    async def test_missing_title_google_first(self):
        await self.check_missing_title(True)

    async def test_backfill_falls_back_after_icloud_get_failure(self):
        await self.link()
        self.activity('i')
        self.a.get = AsyncMock(side_effect=OSError('offline'))
        await enrich.resolve(self.store, self.db, 'p', 'c')
        row, = self.db.run_activities(self.run)
        self.assertEqual(row['title'], 'Linked')

    async def test_run_falls_back_after_icloud_get_failure(self):
        await self.link(reverse=True)
        self.a.clear()
        await self.enrich_run('Linked')

    async def test_run_rejects_reused_hrefs(self):
        await self.link()
        self.a['i'] = card('other', name='Wrong'), '2'
        self.b['g'] = card('i', name='Wrong'), '2'
        await self.enrich_run(None)

    async def enrich_run(self, expected):
        await enrich.enrich(self.store, self.db, [dict(
            activity_id=self.activity('i'), pair_id='p', collection='c', uid='i')])
        row, = self.db.run_activities(self.run)
        self.assertEqual(row['title'], expected)

    async def test_changed_binding_blocks_backfill(self):
        await self.link()
        self.cfg['accounts']['i']['username'] = 'another'
        self.activity('i')
        result = await enrich.resolve(self.store, self.db, 'p', 'c')
        self.assertTrue(result['errors'])
        self.assertEqual(result['resolved'], 0)

    def activity(self, uid, **kw):
        return self.db.add_activity(self.run, '2026-01-01', dict(
            action='update', ident=uid, collection='c', **kw))

    def offline(self):
        return patch('vdirsyncer.cli.utils.storage_instance_from_config',
                     AsyncMock(side_effect=[OSError('offline'), self.b]))

    async def check_fallback(self, reverse):
        await self.link(reverse)
        for uid in ('i', 'g', 'other'):
            self.activity(uid)
        linked = self.b.pop('g')
        self.b['collision'] = card('i', name='Wrong'), '1'
        self.b['moved'] = card('g', name='Wrong'), '1'
        self.b.insert(card('other', name='Independent'))
        self.b['g'] = linked
        with self.offline():
            await enrich.resolve(self.store, self.db, 'p', 'c')
        self.assertEqual({r['ident']: r['title'] for r in self.db.run_activities(self.run)},
                         {'i': 'Linked', 'g': None, 'other': 'Independent'})

    async def test_google_fallback(self):
        await self.check_fallback(False)

    async def test_google_first_in_mapping(self):
        await self.check_fallback(True)

    async def test_skip_preserves_reason(self):
        self.db.add_activity(self.run, '2026-01-01', dict(
            action='skip', ident='i', collection='c', subtitle='Not Found'))
        await enrich.resolve(self.store, self.db, 'p', 'c')
        row, = self.db.run_activities(self.run)
        self.assertEqual((row['title'], row['subtitle']), ('Sam', 'Not Found'))
