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
from uid_links import read_links, write_links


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


def active_links(cfg, pair, short=None):
    from uid_links import link_path
    p = cfg.get('pairs', {}).get(pair, {})
    if p.get('service') != 'contacts':
        return
    for mapping in p.get('collections', []):
        if short is not None and mapping[0] != short:
            continue
        scope = pair, mapping[0]
        local = Local(cfg, scope)
        # Detect either half without requiring working credentials.
        if link_path(local.guard).exists() and read_links(local.guard):
            yield scope
        elif local.status.is_file():
            with closing(local.connect()) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='cacs_links'").fetchone():
                    yield scope


def has_links(cfg, pair, short=None):
    from mapping_safety import linked_mappings
    if cfg.get('pairs', {}).get(pair, {}).get('service') != 'contacts':
        return False
    return any(active_links(cfg, pair, short)) or any(
        any(active_links(cfg, pid, m[0])) for pid, m in linked_mappings(cfg, pair, short))


def check_pair(cfg, pid, updated):
    from mapping_safety import linked_mappings
    def topology(settings, scope):
        pairs = settings['pairs']
        p = pairs.get(scope[0], {})
        def key(name, m):
            entry = pairs[name]
            return (name, entry['service'], entry['a'], entry['b'], *m[:3],
                    confgen.mapping_dirconf(m, entry)[0])
        primary = [key(scope[0], m) for m in p.get('collections', []) if m[0] == scope[1]]
        return primary, sorted(key(k, m) for k, m in linked_mappings(settings, *scope))
    pairs = dict(cfg['pairs'])
    if updated is None:
        pairs.pop(pid, None)
    else:
        pairs[pid] = updated
    for name in cfg['pairs']:
        for scope in active_links(cfg, name):
            require(topology(cfg, scope) == topology({'pairs': pairs}, scope),
                    'Cannot change address books or mirrors with linked contacts.')


class Local:
    def __init__(self,cfg,scope):
        pair,collection = scope
        p = cfg['pairs'][pair]
        accounts = [p['a'],p['b']]
        self.kinds = [cfg['accounts'][a].get('kind', 'caldav') for a in accounts]
        mapping, = [c for c in p['collections'] if c[0]==collection]
        self.cfg, self.scope = cfg, scope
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

    def links(self, *, reconnect=None):
        # Cross-check a second copy of the binding in the planner transaction.
        # A missing sidecar must not silently revert to raw-UID synchronization.
        links = read_links(self.guard)
        stamp = None
        if self.status.is_file():
            with closing(self.connect()) as db:
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='cacs_links'").fetchone():
                    stamp, = db.execute('SELECT checksum, binding FROM cacs_links').fetchall()
        require(bool(links) == bool(stamp), 'Contact link state incomplete. Check your backup.')
        if stamp:
            from dup_core import resolve, mapping_binding
            configs = resolve(self.cfg, *self.scope, reconnect=reconnect)
            require(stamp == (digest(links), mapping_binding(self.cfg, configs, [self.scope])),
                    'Contact links or provider identity changed.')
        return links

    def snapshot(self,members, *, reconciling=False):
        require(self.status.is_file(), 'Mapping status missing. Review synchronization first.')
        uids = {c['uid'] for c in members}
        with closing(self.connect()) as db:
            require(not db.execute('SELECT 1 FROM new_status LIMIT 1').fetchone(),
                    'Mapping status is busy.')
            rows = [list(r) for r in db.execute('SELECT * FROM status ORDER BY ident') if r[0] in uids]
        guard = json.loads(self.guard.read_text()) if self.guard.exists() else []
        require(isinstance(guard,list) and all(re.fullmatch('[a-f0-9]{64}',k) for k in guard),
                'Invalid contact guard.')
        result = dict(status=rows,guard=sorted(guard))
        links = read_links(self.guard) if reconciling else self.links()
        if links:  # retain exact compatibility with unlinked v0.1.2 journals
            result['links'] = links
        return result

    def review_status(self, db):
        require(not db.execute('SELECT 1 FROM new_status LIMIT 1').fetchone(),
                'Mapping status is busy.')
        return {r[0]: r for r in db.execute('SELECT * FROM status ORDER BY ident')}

    def guard_revision(self):
        stamp = self.guard.stat()
        return stamp.st_ino, stamp.st_ctime_ns

    def release_link(self, uid, endpoints, status, links, guard, keys, revision, *, grants=frozenset()):
        def unchanged():
            return (self.links() == links and load_guard(self.guard) == guard
                    and self.guard_revision() == revision)

        # Only the canonical planner row may change. A failure before the final
        # guard replacement keeps both physical contacts under review.
        records = [{uid: c} for c in endpoints]
        row = (uid, *(c['href'] for c in endpoints), *(Item(c['raw']).hash for c in endpoints),
               *(c['etag'] for c in endpoints))
        validate(records, [row])
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            require(self.review_status(db) == status and unchanged(), 'Mapping changed. Scan again.')
            if self.pairs[self.scope[0]].get('photo_policy') == 'local':
                # A photo-only edit before the next scan still needs the shared
                # baseline of each newly accepted full hash.
                from linked_sync import without_photo
                db.execute('CREATE TABLE IF NOT EXISTS photo_projection '
                           '(full_hash TEXT PRIMARY KEY, shared_hash TEXT NOT NULL)')
                db.executemany('INSERT OR REPLACE INTO photo_projection VALUES (?, ?)',
                               [(Item(c['raw']).hash, without_photo(Item(c['raw'])).hash)
                                for c in endpoints])
            changed = db.execute('UPDATE status SET hash_a=?,hash_b=?,etag_a=?,etag_b=? WHERE ident=?',
                                 (*row[3:], uid))
            require(changed.rowcount == 1 and self.review_status(db) == {**status, uid: row},
                    'Status validation failed.')
        require(unchanged(), 'Contact hold changed. Scan again.')
        # Content fingerprints can belong to other contacts. Never clear them.
        remaining = sorted((guard - keys) | grants)
        atomic(self.guard, json.dumps(remaining).encode() if remaining else None)

    def reconcile(self,payload,rows):
        before = payload['before']
        uids = {c['uid'] for c in before} | set(payload.get('link_scope', []))
        records = [{c['uid']:c for c in rows if c['book']==kind and c['uid'] in uids}
                   for kind in self.kinds]
        # Store a single planner identity, but the original provider-specific
        # href, ETag and content hash on each side. Never change a remote UID.
        old = payload['local']
        links = payload.get('links_after', old.get('links', []))
        for link in links:
            apple, google = link['icloud']['uid'], link['google']['uid']
            if not uids.intersection((apple, google)):
                continue
            for book, side in zip(self.kinds, records):
                endpoint = link[book]
                require(side.get(endpoint['uid'], {}).get('href') == endpoint['href'] and
                        not (set(side) & ({apple, google} - {endpoint['uid']})),
                        'Linked contact identity changed.')
            remote = records[self.kinds.index('google')]
            remote[apple] = remote.pop(google)
        paired = []
        for uid in sorted(set(records[0]) & set(records[1])):
            a,b = [r[uid] for r in records]
            paired.append([uid,a['href'],b['href'],Item(a['raw']).hash,Item(b['raw']).hash,
                           a['etag'],b['etag']])
        validate(records,paired)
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
        scope = before + [{'uid': uid} for uid in payload.get('link_scope', [])]
        current = self.snapshot(scope, reconciling=True)
        require(current.get('links', []) in (old.get('links', []), links), 'Contact links changed.')
        require(current['status'] in (old['status'],paired) and current['guard'] in (old['guard'],guard),
                'Mapping state changed during repair.')
        self.protect_mirrors(payload['targets'],uids)
        with closing(self.connect()) as db,db:
            db.execute('BEGIN IMMEDIATE')
            db.executemany('DELETE FROM status WHERE ident=?',[(uid,) for uid in uids])
            db.executemany('INSERT INTO status VALUES(?,?,?,?,?,?,?)',paired)
            if links:
                from dup_core import resolve, mapping_binding
                configs = resolve(self.cfg, *self.scope)
                binding = mapping_binding(self.cfg, configs, [self.scope])
                db.execute('CREATE TABLE IF NOT EXISTS cacs_links(checksum TEXT, binding TEXT)')
                db.execute('DELETE FROM cacs_links')
                db.execute('INSERT INTO cacs_links VALUES(?,?)', (digest(links), binding))
            elif old.get('links'):
                db.execute('DROP TABLE IF EXISTS cacs_links')
        if current.get('links', []) != links:
            write_links(self.guard, links)
        if current['guard']!=guard:
            atomic(self.guard,json.dumps(guard).encode() if guard else None)
        expected = dict(status=paired,guard=guard)
        if links:
            expected['links'] = links
        require(self.snapshot(scope)==expected, 'Status validation failed.')
