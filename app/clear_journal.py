"""Durable Clear inventory and mapping guards. Runner serializes writes per pair."""
from contextlib import closing
import json
import secrets
import sqlite3
import time

TTL = 1800


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def init(db_path):
    with closing(connect(db_path)) as db:
        db.executescript("""
        CREATE TABLE IF NOT EXISTS clear_runs(
            token TEXT PRIMARY KEY, pair TEXT NOT NULL, params TEXT NOT NULL,
            binding TEXT NOT NULL, stage TEXT NOT NULL, expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS clear_maps(
            token TEXT, collection TEXT, label TEXT, listed INTEGER DEFAULT 0,
            blocked INTEGER DEFAULT 0, reset INTEGER DEFAULT 0, error TEXT,
            PRIMARY KEY(token,collection));
        CREATE INDEX IF NOT EXISTS clear_guards ON clear_maps(token,collection) WHERE blocked;
        CREATE TABLE IF NOT EXISTS clear_items(
            token TEXT, collection TEXT, href TEXT, etag TEXT, digest TEXT,
            state TEXT DEFAULT 'queued', error TEXT,
            PRIMARY KEY(token,collection,href));
        """)


def holds(db_path) -> list[tuple[str, str]]:
    with closing(connect(db_path)) as db:
        return [tuple(r) for r in db.execute("""SELECT DISTINCT pair,collection
            FROM clear_maps JOIN clear_runs USING(token) WHERE blocked""")]


def blocked(db_path, pair, collection=None):
    with closing(connect(db_path)) as db:
        return bool(db.execute("""SELECT 1 FROM clear_maps JOIN clear_runs USING(token)
            WHERE pair=? AND blocked AND (? IS NULL OR collection=?) LIMIT 1""",
            (pair, collection, collection)).fetchone())


def start(db, params, binding, labels, token, execute):
    payload = json.dumps(params, sort_keys=True)
    if token is None and not execute:
        token = secrets.token_urlsafe(32)
        with db:
            db.execute("INSERT INTO clear_runs VALUES(?,?,?,?,'preview',?)",
                       (token, params['pair'], payload, binding, time.time()+TTL))
            db.executemany('INSERT INTO clear_maps(token,collection,label) VALUES(?,?,?)',
                           ((token, k, v) for k, v in labels.items()))
        return token
    run = db.execute('SELECT * FROM clear_runs WHERE token=?', (token,)).fetchone()
    # A started operation must remain resumable across midnight, without
    # recomputing its original selection or moving its date boundary.
    if run and run['stage'] == 'deleting':
        saved = json.loads(run['params'])
        payload = json.dumps(dict(params, cutoff=saved['cutoff'], timezone=saved['timezone']),
                             sort_keys=True)
    allowed = ('ready', 'deleting') if execute else ('preview', 'ready')
    if (not run or run['stage'] not in allowed or run['params'] != payload
            or run['binding'] != binding
            or (run['stage'] != 'deleting' and time.time() >= run['expires'])):
        raise ValueError('Expired or mismatched Clear preview')
    if execute and run['stage'] == 'ready':
        with db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("""SELECT 1 FROM clear_maps JOIN clear_runs USING(token)
                    WHERE pair=? AND blocked AND collection IN
                    (SELECT collection FROM clear_maps WHERE token=?) LIMIT 1""",
                    (params['pair'], token)).fetchone():
                raise ValueError('Resume the unfinished Clear first')
            db.execute("UPDATE clear_runs SET stage='deleting' WHERE token=?", (token,))
            db.execute("""UPDATE clear_maps SET blocked=1 WHERE token=? AND collection IN
                (SELECT collection FROM clear_items WHERE token=? AND state='selected')""",
                (token, token))
    return token


def update(db, key, href=None, **fields):
    table = 'clear_maps' if href is None else 'clear_items'
    assignments = ','.join(f'{k}=?' for k in fields)
    query = f'UPDATE {table} SET {assignments} WHERE token=? AND collection=?'
    if href is not None:
        query += ' AND href=?'
        key = (*key, href)
    with db:
        db.execute(query, (*fields.values(), *key))


def report(db, token, deleted_now=0):
    run = db.execute('SELECT * FROM clear_runs WHERE token=?', (token,)).fetchone()
    rows, errors = [], []
    for mapping in db.execute('SELECT * FROM clear_maps WHERE token=?', (token,)):
        short = mapping['collection']
        row = dict(collection=short, label=mapping['label'], reset=bool(mapping['reset']),
                   blocked=bool(mapping['blocked']), selected=0, deleted=0, outside=0,
                   protected=0, invalid=0, unreadable=0, changed=0, failed=0,
                   pending=0, processed=0, total=0)
        if mapping['error']:
            errors.append(f"{short}: {mapping['error']}")
            row['failed'] += 1
        for state, error, n in db.execute("""SELECT state,error,count(*) FROM clear_items
                WHERE token=? AND collection=? GROUP BY state,error""", (token, short)):
            row['total'] += n
            if state != 'queued':
                row['processed'] += n
            if state in ('selected','intent','deleted','changed'):
                row['selected'] += n
            if state in ('queued','selected','intent'):
                row['pending'] += n
            else:
                row[state] += n
            if error:
                row['unreadable' if state == 'queued' else 'failed'] += n
                errors.append(f'{short}: {error} ({n})')
        rows.append(row)
    totals = {k: sum(row[k] for row in rows) for k in ('selected','deleted','processed','total')}
    return dict(json.loads(run['params']), token=token, stage=run['stage'], rows=rows,
                ttl_seconds=TTL, expires_at=run['expires'] if run['stage'] in ('preview','ready') else None,
                errors=errors, deleted_now=deleted_now, count=totals.pop('selected'), **totals)


def active(db_path, pair):
    with closing(connect(db_path)) as db:
        db.execute('BEGIN')
        return [report(db, token) for token, in db.execute("""SELECT token FROM clear_runs
            WHERE pair=? AND stage!='done' AND (stage='deleting' OR expires>?)
            ORDER BY rowid DESC""", (pair, time.time()))]