"""Targeted status repair and offline validation against the installed planner."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import tempfile

import confgen
from contact_guard import digest, engine, guard_path, load_guard
from store import vpair_name
from vdirsyncer.sync.status import SqliteStatus, SubStatus, ItemMetadata
from vdirsyncer.vobject import Item
from dup_cards import require


def atomic(path, content):
    path.parent.mkdir(parents=True,exist_ok=True)
    if content is None:
        path.unlink(missing_ok=True)
    else:
        with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(f.name,path)
    fd = os.open(path.parent,os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def validate(records, paired):
    # No sync() or storage handles. Run only vdirsyncer's action generator on
    # a disposable status. A single-sided survivor can only cause an upload.
    with closing(SqliteStatus()) as db:
        db._c.executemany('INSERT INTO status VALUES(?,?,?,?,?,?,?)',paired)
        db._c.commit()
        sides = [engine._StorageInfo(None,SubStatus(db,s)) for s in ('a','b')]
        with db.transaction():
            for i,side in enumerate(sides):
                for uid,c in records[i].items():
                    item = Item(c['raw'])
                    meta = ItemMetadata(href=c['href'],etag=c['etag'],hash=item.hash)
                    side.status.insert_ident(uid,meta)
                    side.set_item_cache(uid,item)
            actions = list(engine._get_actions(*sides))
            require(all(isinstance(a,engine.Upload) for a in actions) and
                    {a.ident for a in actions} == set(records[0]) ^ set(records[1]),
                    'Unsafe follow-up sync detected.')
            # Never commit incomplete, single-sided planner rows.
            for a in actions:
                db.rollback(a.ident)


class Local:
    def __init__(self,cfg,scope):
        pair,collection = scope
        p = cfg['pairs'][pair]
        accounts = [p['a'],p['b']]
        self.kinds = [cfg['accounts'][a]['kind'] for a in accounts]
        mapping, = [c for c in p['collections'] if c[0]==collection]
        self.pairs = cfg['pairs']
        base = Path(confgen.STATUS_PATH)
        self.status = base/vpair_name(pair,collection)/(collection+'.items')
        self.guard = guard_path(base,pair,p,mapping)

    def protect_mirrors(self,targets,uids):
        # Service.targets puts the repaired pair first, then its read-only
        # downstream mappings. Persist holds before releasing the job lock.
        # A retry or selective restore must not discard earlier holds.
        keys = {digest(uid) for uid in uids}
        for pair,collection in targets[1:]:
            p = self.pairs[pair]
            mapping, = [c for c in p['collections'] if c[0]==collection]
            require(confgen.mapping_dirconf(mapping,p)[0]!='both','Expected one-way backup.')
            path = guard_path(confgen.STATUS_PATH,pair,p,mapping)
            saved = load_guard(path) if path.exists() else set()
            if keys - saved:
                atomic(path,json.dumps(sorted(saved | keys)).encode())

    def connect(self):
        return sqlite3.connect(self.status.absolute().as_uri()+'?mode=rw',uri=True)

    def snapshot(self,members):
        require(self.status.is_file(), 'Mapping status missing. Review synchronization first.')
        uids = {c['uid'] for c in members}
        with closing(self.connect()) as db:
            require(not db.execute('SELECT 1 FROM new_status LIMIT 1').fetchone(),
                    'Mapping status is busy.')
            rows = [list(r) for r in db.execute('SELECT * FROM status ORDER BY ident') if r[0] in uids]
        guard = json.loads(self.guard.read_text()) if self.guard.exists() else []
        require(isinstance(guard,list) and all(re.fullmatch('[a-f0-9]{64}',k) for k in guard),
                'Invalid contact guard.')
        return dict(status=rows,guard=sorted(guard))

    def reconcile(self,payload,rows):
        before = payload['before']
        uids = {c['uid'] for c in before}
        records = [{c['uid']:c for c in rows if c['book']==kind and c['uid'] in uids}
                   for kind in self.kinds]
        paired = []
        for uid in sorted(set(records[0]) & set(records[1])):
            a,b = [r[uid] for r in records]
            paired.append([uid,a['href'],b['href'],Item(a['raw']).hash,Item(b['raw']).hash,
                           a['etag'],b['etag']])
        validate(records,paired)
        old = payload['local']
        keys = {digest(uid) for uid in uids}
        shared = set()
        for c in before+rows:
            kind = c['book']
            target = keys if c['uid'] in uids else shared
            target.add(digest(kind,'href',c['href']))
            if c['raw']:
                target.add(digest(kind,'content',Item(c['raw']).hash))
        for r in old['status']:
            for i,kind in enumerate(self.kinds):
                if r[i+1]:
                    keys.add(digest(kind,'href',r[i+1]))
                keys.add(digest(kind,'content',r[i+3]))
        guard = sorted(set(old['guard'])-(keys-shared))
        if 'restore_guard' in payload:
            # Never let the next live sync undo a selective restore. Keep restored
            # identities under review until a deliberate merge releases them.
            guard = sorted(set(old['guard']) | (keys & set(payload['restore_guard'])) |
                           {digest(uid) for uid in uids})
        current = self.snapshot(before)
        require(current['status'] in (old['status'],paired) and current['guard'] in (old['guard'],guard),
                'Mapping state changed during repair.')
        self.protect_mirrors(payload['targets'],uids)
        with closing(self.connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            db.executemany('DELETE FROM status WHERE ident=?',[(uid,) for uid in uids])
            db.executemany('INSERT INTO status VALUES(?,?,?,?,?,?,?)',paired)
        if current['guard']!=guard:
            atomic(self.guard,json.dumps(guard).encode() if guard else None)
        require(self.snapshot(before)==dict(status=paired,guard=guard), 'Status validation failed.')
