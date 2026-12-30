"""Durable repair inventory and write-ahead state. Runner serializes mutations."""
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import sqlite3
import time
import uuid


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def init(db_path):
    with closing(connect(db_path)) as db:
        db.executescript("""
            BEGIN;
            CREATE TABLE IF NOT EXISTS repair_jobs (
                token TEXT, pair TEXT, collection TEXT, selection TEXT, side TEXT,
                threshold INTEGER, execute INTEGER, binding TEXT, updated_at REAL,
                listed INTEGER DEFAULT 0, finished INTEGER DEFAULT 0, error TEXT,
                PRIMARY KEY(token, collection));
            CREATE TABLE IF NOT EXISTS repair_items (
                token TEXT, collection TEXT, href TEXT, etag TEXT,
                status TEXT DEFAULT 'queued', uid TEXT, digest TEXT,
                fingerprint TEXT, new_uid TEXT, expected TEXT, copy_href TEXT, error TEXT,
                PRIMARY KEY(token, collection, href));
            CREATE INDEX IF NOT EXISTS repair_content ON repair_items(token,collection,fingerprint);
            CREATE INDEX IF NOT EXISTS repair_uid ON repair_items(token,collection,uid);
            CREATE INDEX IF NOT EXISTS repair_open ON repair_items(status, token, collection);
            COMMIT;
        """)


def unfinished(db_path, pair, collection=None) -> bool:
    """Include open execute jobs even before inventory or the first write."""
    with closing(connect(db_path)) as db:
        return bool(db.execute("""
            SELECT 1 FROM repair_jobs WHERE execute AND NOT finished
            AND (? IS NULL OR pair=?) AND (? IS NULL OR collection=?) LIMIT 1
        """, (pair, pair, collection, collection)).fetchone())


def blocked(db_path, pair, collection=None):
    with closing(connect(db_path)) as db:
        return bool(db.execute("""
            SELECT 1 FROM repair_jobs JOIN repair_items USING(token,collection)
            WHERE status IN ('uploading','uploaded','deleting','conflict')
            AND (? IS NULL OR pair=?) AND (? IS NULL OR collection=?) LIMIT 1
        """, (pair, pair, collection, collection)).fetchone())


def summary(db, pair=None, token=None):
    rows = db.execute("""
        SELECT token,pair,collection,selection,side,threshold,execute,updated_at,finished,
            count(i.uid) AS processed, count(new_uid) AS count,
            count(CASE WHEN status='fixed' THEN 1 END) AS fixed,
            count(CASE WHEN status IN ('queued','ready','uploading','uploaded','deleting') THEN 1 END) AS pending,
            count(CASE WHEN status='conflict' THEN 1 END) AS conflicts,
            count(CASE WHEN status!='conflict' THEN i.error END) + (j.error IS NOT NULL) AS errors
        FROM repair_jobs j LEFT JOIN repair_items i USING(token,collection)
        WHERE (? IS NULL OR pair=?) AND (? IS NULL OR token=?)
        GROUP BY token,collection ORDER BY updated_at DESC
    """, (pair, pair, token, token))
    for row in rows:
        data = dict(row)
        complete = bool(data.pop('finished'))
        data.update(complete=complete, execute=bool(row['execute']),
                    status='complete' if complete else 'conflict' if row['conflicts'] else 'pending',
                    continuation=None if complete else row['token'])
        yield data


def history(db_path, pair):
    with closing(connect(db_path)) as db:
        rows = list(summary(db, pair))
        for row in rows:
            row['updated_at'] = datetime.fromtimestamp(row['updated_at'], timezone.utc).isoformat()
        return rows


def mapping_id(pair, mapping):
    identity = [pair['a'], pair['b'], pair.get('service', 'calendar'), mapping]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def migrate_mapping_ids(db_path, pid, previous):
    # Resume validates every collection in an open token, even finished siblings.
    with closing(connect(db_path)) as db, db:
        for mapping in previous['collections']:
            legacy = mapping_id(previous, mapping)
            current = mapping_id(previous, mapping[:3])
            if legacy != current:
                db.execute("""
                    UPDATE repair_jobs SET binding = ? || substr(binding, instr(binding, ':'))
                    WHERE pair=? AND collection=? AND substr(binding, 1, instr(binding, ':')) = ?
                    AND token IN (SELECT token FROM repair_jobs WHERE pair=? AND execute AND NOT finished)
                """, (current, pid, mapping[0], legacy + ':', pid))


def start(db, pair, selection, side, threshold, execute, bindings, token, *, legacy_ids=None):
    args = (pair, selection, side, threshold, execute)
    if token is None and execute:
        for row in db.execute('SELECT * FROM repair_jobs WHERE pair=? AND execute AND NOT finished', (pair,)):
            if row['collection'] in bindings:
                token = row['token']
                break
    if token is not None:
        rows = db.execute('SELECT * FROM repair_jobs WHERE token=?', (token,)).fetchall()
        columns = ('pair', 'selection', 'side', 'threshold', 'execute')
        if set(bindings) != {r['collection'] for r in rows} or any(
                tuple(r[k] for k in columns) != args for r in rows):
            raise ValueError('Resume with the original repair selection and settings')
        with db:
            for row in rows:
                before = row['binding']
                current = bindings[row['collection']]
                if current == before:
                    continue
                # Upgrade only a verified full-mapping hash; retain the storage target check.
                mapping_id, _, target = before.partition(':')
                if legacy_ids and mapping_id == legacy_ids[row['collection']]:
                    before = current.partition(':')[0] + ':' + target
                if current != before and (row['listed'] or not before.endswith(':') or not current.startswith(before)):
                    raise ValueError('Repair target changed')
                db.execute('UPDATE repair_jobs SET binding=? WHERE token=? AND collection=?',
                           (current, token, row['collection']))
        return token
    token = uuid.uuid4().hex
    with db:
        db.executemany("""INSERT INTO repair_jobs
            (token,collection,pair,selection,side,threshold,execute,binding,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?)""", [(token, k, *args, v, time.time()) for k,v in bindings.items()])
    return token


def update(db, key, href=None, **fields):
    # Column names only come from internal keyword arguments.
    table = 'repair_jobs' if href is None else 'repair_items'
    with db:
        if href is None:
            fields['updated_at'] = time.time()
        else:
            db.execute('UPDATE repair_jobs SET updated_at=? WHERE token=? AND collection=?',
                       (time.time(), *key))
        assignment = ','.join(f'{name}=?' for name in fields)
        where = 'token=? AND collection=?' + ('' if href is None else ' AND href=?')
        params = (*fields.values(), *key) if href is None else (*fields.values(), *key, href)
        if db.execute(f'UPDATE {table} SET {assignment} WHERE {where}', params).rowcount != 1:
            raise RuntimeError('Missing repair journal entry')
