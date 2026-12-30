import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import enrich
import confgen
from vdirsyncer.vobject import Item
from vdirsyncer.sync.status import SqliteStatus


def card(uid, extra='', name='Sam', mail='a@example.com'):
    return Item(f'BEGIN:VCARD\r\nVERSION:3.0\r\nUID:{uid}\r\nFN:{name}\r\nEMAIL:{mail}\r\n{extra}END:VCARD\r\n')


class Book(dict):
    async def list(self):
        for h, (_, tag) in self.items():
            yield h, tag

    async def get_multi(self, hrefs):
        for h in hrefs:
            yield h, *self[h]

    async def _put(self, href, item, tag):
        assert tag is None and href not in self
        self[href] = item, '"3"'
        return href, '"3"'

    async def get(self, href):
        from vdirsyncer.exceptions import NotFoundError
        if href not in self:
            raise NotFoundError(href)
        return self[href]

    async def delete(self, href, tag):
        assert self[href][1] == tag
        del self[href]

    async def update(self, href, item, tag):
        assert self[href][1] == tag
        new = f'"{int(tag[1:-1])+1}"'
        self[href] = item, new
        return new

    def insert(self, item):
        self[item.uid] = (item, '"1"')


class TestService(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # The 400-copy case commits hundreds of durable progress records.
        import os
        ram = self._testMethodName == 'test_personal_copies' and os.access('/dev/shm', os.W_OK | os.X_OK)
        tmp = tempfile.TemporaryDirectory(dir='/dev/shm' if ram else None)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.status = self.root / 'status'
        self.path = self.status / 'p__c/c.items'
        self.path.parent.mkdir(parents=True)
        SqliteStatus(str(self.path)).close()
        for mod in (enrich, confgen):
            self.enterContext(patch.object(mod, 'STATUS_PATH', str(self.status)))
        self.enterContext(patch.object(enrich, 'TOKEN_DIR', str(self.root)))
        (self.root / 'acc_g_card.token').write_text('offline')
        (self.status / 'p.collections').write_text(json.dumps({'collections': [['c', [
            {'collection':'a', 'url':'https://example.invalid/a/'}, {'collection':'b'}]]]}))
        self.cfg = {'accounts': {'i': {'kind':'icloud'}, 'g':{'kind':'google'}},
                    'pairs': {'p':{'service':'contacts', 'a':'i', 'b':'g', 'collections':[['c','a','b']]}}}
        self.scope = dict(pair='p', collection='c')
        self.a, self.b = Book(), Book()
        self.a.insert(card('1', 'TEL:+49 123-45678\r\n'))
        self.b.insert(card('1'))
        async def open_book(conf, **kwargs):
            return {'a':self.a,'b':self.b}[conf['collection']]
        self.enterContext(patch('vdirsyncer.cli.utils.storage_instance_from_config', open_book))
        self.restart()

    def restart(self):
        from dup_core import Service
        self.s = Service(self.root/'backups', str(self.root/'db'))

    async def scan(self):
        return (await self.s.call(self.cfg, 'scan', self.scope))['groups']

    async def test_scan(self):
        self.b.insert(card('x', mail='other@x.net'))
        self.assertEqual(await self.scan(), [])
        self.a.insert(card('2', mail='A@EXAMPLE.COM'))
        self.b.insert(card('3', 'TEL:tel:004912345678\r\n', mail='third@x.net'))
        group, = await self.scan()
        self.assertEqual(len(group['cards']), 4)
        self.assertEqual({c['book'] for c in group['cards'] if c['recommended']}, {'icloud','google'})
        self.assertEqual(self.s.targets(self.cfg,'scan',self.scope), [('p','c')])
        self.cfg['pairs']['p']['direction'] = 'a_to_b'
        with self.assertRaises(ValueError):
            await self.scan()
    async def request(self, action, **data):
        return await self.s.call(self.cfg,action,data)

    async def preview(self, **choices):
        g, = await self.scan()
        keepers = {c['book']:c['id'] for c in g['cards'] if c['recommended']}
        return await self.request('preview',**self.scope,group=g['id'],keepers=keepers,choices=choices)

    async def test_protect(self):
        self.a.insert(card('2','X-ABME:1\r\n'))
        g, = await self.scan()
        self.assertEqual(sum(c['protected'] for c in g['cards']),1)
        with self.assertRaises(ValueError):
            await self.preview()
        ident = g['cards'][0]['id']
        await self.request('protect',**self.scope,id=ident,protected=True)
        self.restart()
        self.assertTrue((await self.scan())[0]['cards'][0]['protected'])
        await self.request('protect',**self.scope,id=ident,protected=False)
        self.assertFalse((await self.scan())[0]['cards'][0]['protected'])
    async def test_preview_conflict(self):
        self.a.insert(card('2','NOTE:note\r\n',name='Samuel'))
        group, = await self.scan()
        self.assertEqual(set(group['conflicts']['FN']),{'Sam','Samuel'})
        for choices in ({},{'FN':'arbitrary'}):
            with self.assertRaises(ValueError):
                await self.preview(**choices)
        plan = await self.preview(FN='Sam')
        self.assertTrue(plan['changes'])
        self.assertEqual(self.s.targets(self.cfg,'apply',plan),[('p','c')])
        self.assertFalse(self.s.blocked('p',None))
        self.assertEqual(len(self.a),2)
        self.assertEqual((await self.request('history'))['items'],[])
    async def test_apply(self):
        import sqlite3, zipfile
        from contact_guard import digest
        guard = self.status/'contact-guard'/(digest('p',['i','g'],['c','a','b'])+'.json')
        guard.parent.mkdir()
        guard.write_text(json.dumps([digest('2'),digest('x')]))
        self.a.insert(card('2','PHOTO;ENCODING=b:YWJj\r\nitem1.X-FOO:bar\r\n'))
        plan = await self.preview()
        token = plan['token']
        await self.request('apply',token=token)
        self.assertEqual(list(self.a),['1'])
        for book in [self.a,self.b]:
            self.assertIn('PHOTO;ENCODING=b:YWJj',book['1'][0].raw)
            self.assertIn('item1.X-FOO:bar',book['1'][0].raw)
        with zipfile.ZipFile(self.s.download(token)) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(len([s for s in z.namelist() if s.endswith('.vcf')]),3)
            self.assertTrue({'status.json','guard.json'} <= set(z.namelist()))
        self.assertEqual(json.loads(guard.read_text()),[digest('x')])
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        self.assertEqual(db.execute('SELECT ident,etag_a,etag_b FROM status').fetchall(),[('1','"2"','"2"')])
        item, = (await self.request('history'))['items']
        self.assertTrue(item['can_restore'])
        self.assertFalse(self.s.holds())
        with self.assertRaises(ValueError):
            await self.request('apply',token=token)
    async def test_resume_lost_ack(self):
        self.a.insert(card('2','ORG:Acme\r\n'))
        token = (await self.preview())['token']
        real = self.a.update
        async def lost(*args):
            await real(*args)
            raise TimeoutError('secret')
        self.a.update = lost
        with self.assertRaisesRegex(ValueError,'^((?!secret).)*$'):
            await self.request('apply',token=token)
        self.assertIn('2',self.a)
        self.restart()
        self.assertTrue(self.s.blocked('p'))
        self.assertFalse(self.s.blocked('p','other'))
        self.assertTrue((await self.request('history'))['items'][0]['can_resume'])
        await self.request('resume',token=token)
        self.assertFalse(self.s.holds())
        self.assertNotIn('2',self.a)
    async def test_selective_restore(self):
        original = card('2','ORG:Acme\r\n')
        self.a.insert(original)
        self.b.insert(card('2'))
        g, = await self.scan()
        selected, = [c['id'] for c in g['cards'] if c['book']=='icloud' and 'ORG' not in c['fields']]
        # Select the other card to keep the provider-preferred recommendation irrelevant.
        keep = {c['book']:c['id'] for c in g['cards'] if 'TEL' in c['fields']}
        from contact_guard import digest
        keep['google'] = digest('google','1','1')
        plan = await self.request('preview',**self.scope,group=g['id'],keepers=keep,choices={})
        token = plan['token']
        await self.request('apply',token=token)
        rp = await self.request('restore_preview',token=token,ids=[digest('icloud','2','2')])
        self.assertNotEqual(token,rp['token'])
        self.assertNotIn('2',self.a)
        await self.request('restore',token=rp['token'])
        self.assertEqual(self.a['2'][0].raw,original.raw)
        self.assertNotIn('2',self.b)
        self.assertFalse(self.s.holds())
    async def test_retention(self):
        self.a.insert(card('2'))
        token = (await self.preview())['token']
        await self.request('apply',token=token)
        await self.request('pin',token=token,pinned=True)
        await self.request('retention',days=10)
        self.restart()
        import time
        future = time.time()+11*86400
        with patch('dup_state.time.time',return_value=future):
            history = await self.request('history')
            self.assertEqual(history['days'],10)
            self.assertTrue(history['items'][0]['pinned'])
            await self.request('pin',token=token,pinned=False)
            self.assertEqual((await self.request('history'))['items'],[])
            self.assertFalse((self.root/'backups'/(token+'.zip')).exists())
    async def test_backup_scope_and_hold(self):
        self.cfg['accounts']['r'] = {'kind':'carddav'}
        self.cfg['pairs']['mirror'] = dict(service='contacts',a='i',b='r',direction='a_to_b',
            collections=[['copy','a','dest'],['unrelated','different','other']])
        self.assertEqual(self.s.targets(self.cfg,'scan',self.scope),[('p','c'),('mirror','copy')])
        response = await self.request('scan',**self.scope)
        self.assertTrue(any('copy' in b for b in response['backups']))
        self.a.insert(card('2'))
        token = (await self.preview())['token']
        async def fail(*args):
            raise TimeoutError()
        self.a.delete = fail
        with self.assertRaises(ValueError):
            await self.request('apply',token=token)
        self.restart()
        self.assertTrue(self.s.blocked('mirror','copy'))
        self.assertFalse(self.s.blocked('mirror','unrelated'))
    async def test_stale_and_protected(self):
        self.a.insert(card('2'))
        token = (await self.preview())['token']
        self.a['2'] = self.a['2'][0], '"9"'
        with self.assertRaises(ValueError):
            await self.request('apply',token=token)
        plan = await self.preview()
        g, = await self.scan()
        await self.request('protect',**self.scope,id=g['cards'][0]['id'],protected=True)
        with self.assertRaises(ValueError):
            await self.request('apply',token=plan['token'])
        self.assertEqual(len(self.a),2)
        self.assertFalse(self.s.holds())

    async def test_self_email(self):
        self.cfg['accounts']['i']['username'] = 'A@example.com'
        self.a.insert(card('2'))
        group, = await self.scan()
        self.assertTrue(all(c['account_match'] and not c['protected'] for c in group['cards']))
        with self.assertRaisesRegex(ValueError, 'personal'):
            await self.preview()

    async def test_personal_copies(self):
        self.cfg['accounts']['i']['username'] = 'A@example.com'
        self.b.insert(self.a['1'][0])
        for i in range(400):
            self.a.insert(card(str(i+2)))
        originals = self.a['1'], self.b['1']
        group, = await self.scan()
        for c in group['cards']:
            if c['recommended']:
                with self.assertRaisesRegex(ValueError, 'personal'):
                    await self.preview()
                await self.request('protect', **self.scope, id=c['id'], protected=True)
        plan = await self.preview()
        await self.request('apply', token=plan['token'])
        self.assertEqual((self.a, self.b), ({'1': originals[0]}, {'1': originals[1]}))
        with self.assertRaisesRegex(ValueError, 'protected'):
            await self.request('restore_preview', token=plan['token'], ids=[])

    async def test_add_only_and_protection_change(self):
        self.a.insert(card('2','NOTE:extra\r\n',name='Samuel'))
        g, = await self.scan()
        keepers = {c['book']:c['id'] for c in g['cards'] if c['recommended']}
        async def protect(value):
            await self.request('protect', **self.scope, id=keepers['icloud'], protected=value)
        await protect(True)
        async def preview(confirm, name='Sam'):
            return await self.request('preview', **self.scope, group=g['id'], keepers=keepers,
                                      choices={'FN':name}, confirm_protected=confirm)
        for value in (False, 'true', 1):
            with self.assertRaises(ValueError):
                await preview(value)
        with self.assertRaises(ValueError):
            await preview(True, 'Samuel')
        plan = await preview(True)
        await protect(False)
        with self.assertRaisesRegex(ValueError, 'expired'):
            await self.request('apply', token=plan['token'])
        self.assertIn('2',self.a)
        await protect(True)
        await self.request('apply', token=(await preview(True))['token'])
        for book in (self.a,self.b):
            self.assertIn('NOTE:extra',book['1'][0].raw)
            self.assertIn('FN:Sam\r\n',book['1'][0].raw)

    async def test_chain_and_confidence(self):
        self.a.insert(card('2','TEL:12345678\r\n'))
        self.a.insert(card('3','TEL:12345678\r\n', mail='third@example.com'))
        with self.assertRaisesRegex(ValueError, 'shared'):
            await self.preview()
        del self.a['3']
        email = (await self.scan())[0]['confidence']
        self.b.insert(self.a['1'][0])
        self.a.insert(card('2','TEL:+4912345678\r\n'))
        self.assertNotEqual(email,(await self.scan())[0]['confidence'])

    async def test_changed_back_still_requires_preview(self):
        self.a.insert(card('2'))
        group, = await self.scan()
        plan = await self.preview()
        for value in (True, False):
            await self.request('protect', **self.scope, id=group['cards'][0]['id'], protected=value)
        with self.assertRaises(ValueError):
            await self.request('apply', token=plan['token'])
        self.assertIn('2',self.a)

    async def test_multiple_markers(self):
        for uid in ('1','2'):
            self.a.insert(card(uid,'X-ME:1\r\n'))
        with self.assertRaisesRegex(ValueError, 'Multiple protected'):
            await self.preview()

    async def test_marker_keeper(self):
        self.a.insert(card('1', 'X-ABME:1\r\n'))
        self.a.insert(card('2'))
        g, = await self.scan()
        marker, = [c for c in g['cards'] if c['protected']]
        with self.assertRaisesRegex(ValueError, 'built-in'):
            await self.request('protect', **self.scope, id=marker['id'], protected=False)
        original = self.a['1']
        await self.request('apply', token=(await self.preview())['token'])
        self.assertEqual(self.a, {'1': original})
        self.assertNotIn('X-ABME', self.b['1'][0].raw)

    async def test_lost_delete_ack_and_corrupt_archive(self):
        self.a.insert(card('2'))
        token = (await self.preview())['token']
        async def lost(h,tag):
            del self.a[h]
            raise TimeoutError()
        self.a.delete = lost
        with self.assertRaises(ValueError):
            await self.request('apply',token=token)
        path = self.s.download(token)
        backup = path.read_bytes()
        path.write_bytes(b'damaged')
        self.restart()
        with self.assertRaises(ValueError):
            await self.request('resume',token=token)
        self.assertTrue(self.s.blocked('p'))
        path.write_bytes(backup)
        await self.request('resume',token=token)
        self.assertFalse(self.s.blocked('p'))

    async def test_400(self):
        for i in range(2,402):
            self.a.insert(card(str(i)))
        g, = await self.scan()
        self.assertEqual(len(g['cards']),402)
        self.assertEqual(len((await self.preview())['changes']),402)
    async def test_preview_identifies_fields_and_provider_loss(self):
        self.a.insert(card('2','NOTE:one\r\nPHOTO;ENCODING=b:'+('YWJj'*60)+'\r\n'))
        plan = await self.preview()
        self.assertIn('PHOTO',' '.join(plan['changes']))
        self.assertIn('UID',' '.join(plan['changes']))
        real = self.b.update
        sent = []
        async def lossy(h,item,tag):
            sent.append(item.raw)
            return await real(h,card('1'),tag)
        self.b.update = lossy
        with self.assertRaises(ValueError):
            await self.request('apply',token=plan['token'])
        self.assertIn('2',self.a)
        self.assertTrue(self.s.blocked('p'))
        self.assertLessEqual(max(len(l.encode()) for l in sent[0].splitlines()),75)
    async def test_complete_restore(self):
        self.a.insert(card('2','ORG:Acme\r\n'))
        before = [{h:item.raw for h,(item,_) in book.items()} for book in (self.a,self.b)]
        token = (await self.preview())['token']
        await self.request('apply',token=token)
        plan = await self.request('restore_preview',token=token,ids=[])
        await self.request('restore',token=plan['token'])
        after = [{h:item.raw for h,(item,_) in book.items()} for book in (self.a,self.b)]
        self.assertEqual(before,after)
        self.assertFalse(self.s.holds())

    async def test_single_side_only(self):
        self.b.clear()
        self.a.insert(card('2','ORG:Acme\r\n'))
        token = (await self.preview())['token']
        await self.request('apply',token=token)
        self.assertFalse(self.b)
        self.assertEqual(len(self.a),1)
        self.assertFalse(self.s.holds())
