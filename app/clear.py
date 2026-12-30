"""Clear only the durable, explicitly confirmed inventory. No background retries."""
from contextlib import closing
from datetime import datetime, timedelta
import hashlib
import json
import os
import time
from zoneinfo import ZoneInfo

import aiohttp
from vdirsyncer.exceptions import NotFoundError, PreconditionFailed
import clear_journal as journal
import enrich
from mapping_safety import checked_deltas
from fixuids import strong
from store import vpair_name

MAX_ITEMS = 10000


def _check_mapping(pair_id, short):
    for name in (pair_id, short):
        if (not isinstance(name, str) or not name.strip() or name in ('.', '..')
                or '/' in name or '\\' in name or '\x00' in name):
            raise ValueError('Invalid mapping name')
    base = os.path.join(enrich.STATUS_PATH, vpair_name(pair_id, short))
    if os.path.islink(base):
        raise ValueError('Invalid status directory')
    return base


def _reset_sync_status(pair_id: str, short: str) -> list[str]:
    """Delete vdirsyncer's per-mapping sync status so the next sync is treated as
    a fresh first sync. Without this, vdirsyncer trips its "Storage was completely
    emptied" guard after we deliberately cleared a side and refuses to sync."""
    removed: list[str] = []
    base = _check_mapping(pair_id, short)
    for suffix in (".items", ".items-journal", ".items-wal", ".items-shm"):
        path = os.path.join(base, short + suffix)
        try:
            os.remove(path)
            removed.append(path)
        except FileNotFoundError:
            pass
        try:
            os.lstat(path)
        except FileNotFoundError:
            continue
        raise OSError('Status file still exists')
    return removed


def identity(config):
    # Bind routing and account identity, not credentials that may need rotation
    # before an interrupted operation can resume.
    fields = ('name', 'kind', 'type', 'username', 'url', 'cal_url', 'card_url',
              'collection', 'client_id', 'token_file')
    return {k: config.get(k) for k in fields}


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


async def preview(db, key, storage, budget, cutoff, zone):
    if not db.execute('SELECT listed FROM clear_maps WHERE token=? AND collection=?', key).fetchone()[0]:
        listing = []
        async for href, tag in storage.list():
            if not isinstance(href, str) or not href.strip():
                raise ValueError('Missing resource identifier')
            listing.append((*key, href, tag))
        with db:
            db.executemany('INSERT INTO clear_items(token,collection,href,etag) VALUES(?,?,?,?)', listing)
            db.execute('UPDATE clear_maps SET listed=1 WHERE token=? AND collection=?', key)
    queued = db.execute("""SELECT href,etag FROM clear_items WHERE token=? AND collection=?
            AND state='queued' ORDER BY error IS NOT NULL,rowid LIMIT ?""", (*key, budget)).fetchall()
    for href, version in queued:
        try:
            item, tag = await storage.get(href)
            if not strong(tag) or tag != version:
                raise ValueError('Unverified version')
            state = 'selected'
            if cutoff is not None:
                from calendar_data import classify
                state = classify(item.raw, cutoff, zone)
                if state not in ('selected','outside','invalid','protected'):
                    raise ValueError('Unknown classification')
            fingerprint = digest(item.raw)
        except Exception as exc:
            journal.update(db, key, href, error=f'Read/version failed: {type(exc).__name__}')
        else:
            journal.update(db, key, href, state=state, digest=fingerprint, error=None)
    return len(queued)


async def delete_one(db, key, storage, row):
    href = row['href']
    try:
        item, tag = await storage.get(href)
    except NotFoundError:
        if row['state'] == 'intent':
            if any([h == href async for h, _ in storage.list()]):
                raise ValueError('Inconsistent inventory')
            journal.update(db, key, href, state='deleted', error=None)
        else:
            journal.update(db, key, href, state='changed', error=None)
        return
    if tag != row['etag'] or digest(item.raw) != row['digest']:
        if row['state'] == 'intent':
            raise ValueError('Ambiguous delete outcome')
        journal.update(db, key, href, state='changed', error=None)
        return
    journal.update(db, key, href, state='intent', error='Delete outcome unknown')
    try:
        await storage.delete(href, tag)
    except PreconditionFailed:
        journal.update(db, key, href, state='changed', error=None)
        return
    journal.update(db, key, href, state='deleted', error=None)


def finish_map(db, key, pair_id):
    states = {r[0] for r in db.execute(
        'SELECT DISTINCT state FROM clear_items WHERE token=? AND collection=?', key)}
    if states.intersection(('intent', 'selected')):
        return
    if 'deleted' in states:
        try:
            _reset_sync_status(pair_id, key[1])
        except Exception as exc:
            journal.update(db, key, error=f'Status reset failed: {type(exc).__name__}')
            return
    journal.update(db, key, blocked=False, reset='deleted' in states, error=None)


async def run_clear(store, pair_id, side, months, execute, collection=None, *,
                    db_path, token=None, confirmed=False, names=None):
    from vdirsyncer.cli.utils import storage_instance_from_config
    if side not in ('a','b') or type(months) is not int or months < 0 or type(execute) is not bool:
        raise ValueError('Invalid Clear selection')
    cfg = store.get()
    pair = cfg['pairs'].get(pair_id)
    if not pair:
        raise ValueError('Unknown pair')
    svc = pair.get('service','calendar')
    if months and svc != 'calendar':
        raise ValueError('Date filters require a calendar')
    acc_id = pair[side]
    acc = cfg['accounts'][acc_id]
    if acc.get('kind') == 'google':
        suffix = 'cal' if svc == 'calendar' else 'card'
        if not os.path.isfile(os.path.join(enrich.TOKEN_DIR, f'acc_{acc_id}_{suffix}.token')):
            raise ValueError('Connect Google first')
    zone = cfg.get('display_timezone') or 'Europe/Berlin'
    cutoff = datetime.now(ZoneInfo(zone)).date() - timedelta(days=30*months) if months else None
    deltas = enrich._collection_deltas(pair_id)
    configs, labels = {}, {}
    selection = []
    for mapping in pair.get('collections', []):
        short = mapping[0]
        if collection is not None and collection != short:
            continue
        _check_mapping(pair_id, short)
        delta = checked_deltas(deltas, mapping)[0 if side == 'a' else 1]
        conf = enrich.build_collection_config(acc_id, acc, svc, delta) if delta else None
        if not conf or short in configs:
            raise ValueError('Missing or ambiguous mapping; reload collections')
        configs[short] = conf
        labels[short] = (pair.get('labels') or {}).get(short) or short
        selection.append((mapping, [identity(d) for d in deltas[short]], identity(conf)))
    if not configs:
        raise ValueError('No matching collections')
    if execute and (confirmed is not True or (not months and names != labels)):
        raise ValueError('Clear confirmation required')
    params = dict(pair=pair_id, side=side, collection=collection, months=months,
                  account=acc.get('name') or acc_id, timezone=zone,
                  cutoff=cutoff.isoformat() if cutoff else None)
    accounts = [(pair[k], identity(cfg['accounts'][pair[k]])) for k in ('a','b')]
    binding = digest(json.dumps([accounts, svc, selection, labels], sort_keys=True))
    journal.init(db_path)
    budget = MAX_ITEMS
    with closing(journal.connect(db_path)) as db:
        token = journal.start(db, params, binding, labels, token, execute)
        initial = journal.report(db, token)
        if initial['stage'] == 'ready':
            return initial
        before = initial['deleted']
        async with aiohttp.TCPConnector(limit_per_host=4) as conn:
            for short, conf in configs.items():
                key = token, short
                if execute and not db.execute('SELECT blocked FROM clear_maps WHERE token=? AND collection=?', key).fetchone()[0]:
                    continue
                try:
                    if execute:
                        pending = db.execute("""SELECT * FROM clear_items WHERE token=? AND collection=?
                            AND state IN ('selected','intent') ORDER BY rowid LIMIT ?""", (*key,budget)).fetchall()
                        if not pending:
                            finish_map(db, key, pair_id)
                            continue
                    storage = await storage_instance_from_config(conf, create=False, connector=conn)
                    journal.update(db, key, error=None)
                    if not execute:
                        budget -= await preview(db, key, storage, budget, cutoff, zone)
                        continue
                    for row in pending:
                        budget -= 1
                        try:
                            await delete_one(db, key, storage, row)
                        except Exception as exc:
                            journal.update(db, key, row['href'], error=f'Delete failed: {type(exc).__name__}')
                            break
                    finish_map(db, key, pair_id)
                except Exception as exc:
                    journal.update(db, key, error=f'Collection failed: {type(exc).__name__}')
        with db:
            if execute:
                db.execute("""UPDATE clear_runs SET stage='done' WHERE token=? AND NOT EXISTS
                    (SELECT 1 FROM clear_maps WHERE token=? AND blocked)""", (token,token))
            else:
                db.execute("""UPDATE clear_runs SET stage='ready', expires=? WHERE token=? AND stage='preview'
                    AND NOT EXISTS (SELECT 1 FROM clear_maps WHERE token=? AND (NOT listed OR error IS NOT NULL))
                    AND NOT EXISTS (SELECT 1 FROM clear_items WHERE token=? AND state='queued')""",
                    (time.time()+journal.TTL,token,token,token))
        report = journal.report(db, token)
        report['deleted_now'] = report['deleted'] - before
        return report