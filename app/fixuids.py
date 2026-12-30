"""Resumable long-UID repair. Never overwrite or delete without verification."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
import re
from typing import Any

import aiohttp
from vdirsyncer.exceptions import NotFoundError
from vdirsyncer.utils import generate_href

import enrich
from mapping_safety import checked_deltas
import repair_journal as journal

DEFAULT_THRESHOLD = 50
MAX_ITEMS = 10000


class Conflict(Exception):
    pass


def digest(raw):
    return hashlib.sha256(raw.replace("\r\n", "\n").rstrip("\n").encode()).hexdigest()


async def locate(db, key, storage, row):
    """Check only additions and changes against the completed UID inventory."""
    known = {r['href']: r['etag'] for r in db.execute(
        'SELECT href,etag FROM repair_items WHERE token=? AND collection=?', key)}
    copies = {r[0] for r in db.execute("""SELECT copy_href FROM repair_items
        WHERE token=? AND collection=? AND copy_href IS NOT NULL""", key)}
    matches = set()
    unexplained = False
    async for href, tag in storage.list():
        if href in known and tag == known[href] and strong(tag):
            continue
        item, _ = await storage.get(href)
        if item.uid == row['new_uid']:
            matches.add(href)
        elif href not in known and href not in copies:
            unexplained = True
    if len(matches) > 1 or (not matches and unexplained):
        raise Conflict('Ambiguous upload result')
    return next(iter(matches), None)


def strong(tag):
    return isinstance(tag, str) and re.fullmatch(r'"[^"\s]+"', tag)


def verify_original(row, item, tag):
    if not tag or tag != row['etag'] or digest(item.raw) != row['digest'] or item.uid != row['uid']:
        raise Conflict('Original changed or missing version')


async def repair(db, key, storage, row):
    href = row['href']
    status = row['status']
    copy = row['copy_href']
    if status == 'ready':
        if not strong(row['etag']):
            raise Conflict('No strong ETag')
        if db.execute("""SELECT 1 FROM repair_items WHERE token=? AND collection=? AND href<>?
                AND (uid IN (?,?) OR fingerprint=?) LIMIT 1""",
                (*key, href, row['uid'], row['new_uid'], row['fingerprint'])).fetchone():
            raise Conflict('Possible existing duplicate')
    else:
        found = await locate(db, key, storage, row)
        if status != 'uploading' and found != copy:
            raise Conflict('Missing or moved copy')
        copy = found
        if status == 'uploading' and copy:
            journal.update(db, key, href, status='uploaded', copy_href=copy)
    if status == 'ready' or (status == 'uploading' and not copy):
        item, etag = await storage.get(href)
        verify_original(row, item, etag)
        replacement = item.with_uid(row['new_uid'])
        journal.update(db, key, href, status='uploading', error=None)
        copy, _ = await storage.upload(replacement)
        journal.update(db, key, href, status='uploaded', copy_href=copy)
    if not copy or copy == href:
        raise Conflict('Unverified copy location')
    saved, _ = await storage.get(copy)
    if saved.uid != row['new_uid'] or digest(saved.raw) != row['expected']:
        raise Conflict('Copy does not match')
    try:
        current, version = await storage.get(href)
    except NotFoundError:
        if status != 'deleting' or any([h == href async for h, _ in storage.list()]):
            raise Conflict('Original missing')
    else:
        verify_original(row, current, version)
        journal.update(db, key, href, status='deleting', error=None)
        await storage.delete(href, version)
    journal.update(db, key, href, status='fixed', error=None)


async def process(db, key, storage, threshold, execute, samples, budget):
    if not db.execute('SELECT listed FROM repair_jobs WHERE token=? AND collection=?', key).fetchone()[0]:
        listing = {href: tag async for href, tag in storage.list()}
        with db:
            db.executemany('INSERT INTO repair_items(token,collection,href,etag) VALUES (?,?,?,?)',
                           ((*key, h, tag) for h, tag in listing.items()))
            journal.update(db, key, listed=True)
    query = 'SELECT * FROM repair_items WHERE token=? AND collection=?'
    queued = db.execute(query + " AND status='queued' LIMIT ?", (*key, budget)).fetchall()
    scanned = []
    missing = []
    for row in queued:
        href = row['href']
        try:
            try:
                item, tag = await storage.get(href)
            except NotFoundError:
                missing.append(href)
                continue
            uid = item.uid or ''
            new = generate_href() if len(uid) > threshold else None
            if new and len(samples) < 8:
                title, _ = enrich.parse_item(item.raw)
                samples.append((title or uid)[:60])
            expected = digest(item.with_uid(new).raw) if execute and new else None
            fingerprint = digest(item.with_uid('placeholder').raw) if execute and uid else None
            scanned.append((uid, digest(item.raw), fingerprint, 'ready' if expected else 'checked',
                            new, expected, None, *key, href))
        except Exception as exc:
            scanned.append((None, None, None, 'queued', None, None,
                            f'Read failed: {type(exc).__name__}', *key, href))
    if missing:
        present = {h async for h, _ in storage.list()}
        for href in missing:
            error = 'Read failed: NotFoundError' if href in present else None
            scanned.append((None, None, None, 'queued' if error else 'checked',
                            None, None, error, *key, href))
    with db:
        db.executemany("""UPDATE repair_items SET uid=?,digest=?,fingerprint=?,status=?,
            new_uid=?,expected=?,error=? WHERE token=? AND collection=? AND href=?""", scanned)
    if db.execute(query + " AND status='queued' LIMIT 1", key).fetchone():
        return len(queued)
    just_scanned = {row['href'] for row in queued}
    spent = len(queued)
    writes = query + " AND status IN ('ready','uploading','uploaded','deleting') LIMIT ?"
    for row in db.execute(writes, (*key, budget)).fetchall():
        if row['href'] not in just_scanned:
            if spent >= budget:
                continue
            spent += 1
        try:
            await repair(db, key, storage, row)
        except NotFoundError:
            journal.update(db, key, row['href'], status='conflict', error='Missing original or copy')
        except Conflict as exc:
            journal.update(db, key, row['href'], status='conflict', error=str(exc))
        except Exception as exc:
            journal.update(db, key, row['href'], error=f'Repair failed: {type(exc).__name__}')
    # Conflicts are never retried as writes. On a later explicit resume, accept
    # a manual resolution only if exactly one equivalent short-UID item remains.
    if execute and not queued and spent < budget:
        conflicts = db.execute(query + " AND status='conflict' LIMIT ?",
                               (*key, budget - spent)).fetchall()
        if conflicts:
            originals = {r['uid'] for r in conflicts}
            candidates = {r['fingerprint']: [] for r in conflicts}
            remaining = set()
            async for href, _ in storage.list():
                item, tag = await storage.get(href)
                if item.uid in originals:
                    remaining.add(item.uid)
                if item.uid:
                    fp = digest(item.with_uid('placeholder').raw)
                    if fp in candidates:
                        candidates[fp].append((href, item.uid, tag))
            for row in conflicts:
                matches = candidates[row['fingerprint']]
                if row['uid'] in remaining or len(matches) != 1:
                    continue
                href, uid, tag = matches[0]
                if strong(tag) and (uid == row['new_uid'] or len(uid) <= threshold):
                    journal.update(db, key, row['href'], status='fixed', copy_href=href, error=None)
            spent += len(conflicts)
    return spent


async def run_fix(store, pair_id: str, side: str, collection: str | None,
                  threshold: int, execute: bool, *, db_path, continuation=None) -> dict[str, Any]:
    from vdirsyncer.cli.utils import storage_instance_from_config
    if side not in ('a', 'b'):
        raise ValueError('Unknown side')
    cfg = store.get()
    pair = cfg["pairs"].get(pair_id)
    if not pair:
        raise ValueError("Unknown pair")
    svc = pair.get("service", "calendar")
    accs = cfg["accounts"]
    acc_id = pair["a"] if side == "a" else pair["b"]
    acc = accs.get(acc_id, {})
    if not pair.get("collections"):
        raise ValueError("No mappings yet — add mappings and load collections first")
    deltas = enrich._collection_deltas(pair_id)
    if not deltas:
        raise ValueError("Run 'Load collections' first (no discovery cache)")
    if acc.get("kind") == "google":
        suf = "cal" if svc == "calendar" else "card"
        if not os.path.exists(os.path.join(enrich.TOKEN_DIR, f"acc_{acc_id}_{suf}.token")):
            raise ValueError("Connect Google first")
        os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

    threshold = int(threshold) if threshold else DEFAULT_THRESHOLD

    configs = {}
    bindings = {}
    legacy_ids = {}
    for mapping in pair['collections']:
        short = mapping[0]
        if collection and collection != short:
            continue
        if short in configs:
            raise ValueError('Ambiguous mapping; reload collections')
        # A single absent mapping can still be journalled for later discovery.
        # Never start a batch with a missing or stale target.
        delta = None
        if short in deltas or not collection:
            delta = checked_deltas(deltas, mapping)[0 if side == 'a' else 1]
        conf = enrich.build_collection_config(acc_id, acc, svc, delta) if delta else None
        configs[short] = conf
        mapping_id = journal.mapping_id(pair, mapping[:3])
        legacy_ids[short] = journal.mapping_id(pair, mapping)
        target = [(conf or {}).get(k) for k in ('type', 'url', 'username', 'collection')]
        bindings[short] = mapping_id + ':' + (digest(json.dumps(target)) if conf else '')
    if not bindings:
        raise ValueError('Unknown collection')
    journal.init(db_path)
    samples = []
    budget = MAX_ITEMS
    with closing(journal.connect(db_path)) as db:
        token = journal.start(db, pair_id, collection, side, threshold, execute, bindings, continuation,
                              legacy_ids=legacy_ids)
        fixed_before = db.execute("SELECT count(*) FROM repair_items WHERE token=? AND status='fixed'",
                                  (token,)).fetchone()[0]
        async with aiohttp.TCPConnector(limit_per_host=4) as conn:
            for short, conf in configs.items():
                key = (token, short)
                if db.execute('SELECT finished FROM repair_jobs WHERE token=? AND collection=?', key).fetchone()[0]:
                    continue
                if not conf:
                    journal.update(db, key, error='Load collections again')
                    continue
                try:
                    storage = await storage_instance_from_config(conf, create=False, connector=conn)
                    budget -= await process(db, key, storage, threshold, execute, samples, budget)
                except Exception as exc:
                    journal.update(db, key, error=f'Collection failed: {type(exc).__name__}')
                    continue
                unfinished = db.execute("""SELECT 1 FROM repair_items WHERE token=? AND collection=?
                    AND status NOT IN ('checked','fixed') LIMIT 1""", key).fetchone()
                journal.update(db, key, finished=not unfinished, error=None)
        rows = list(journal.summary(db, token=token))
        complete = all(r['complete'] for r in rows)
        errors, notes = [], []
        for short, msg, conflict in db.execute("""
            SELECT collection,error,0 FROM repair_jobs WHERE token=? AND error IS NOT NULL
            UNION ALL SELECT collection,error,status='conflict' FROM repair_items
            WHERE token=? AND error IS NOT NULL
        """, (token, token)):
            (notes if conflict else errors).append(f'{short}: {msg}')
        totals = {k: sum(r[k] for r in rows) for k in ('count','fixed','processed','pending','conflicts')}
        totals['fixed_now'] = totals['fixed'] - fixed_before
        # A lost DELETE reply can leave no long UID in the calendar. Still
        # expose outstanding work so the user can explicitly resume after restart.
        if not execute and complete:
            totals['pending'] = db.execute("""SELECT count(*) FROM repair_jobs j
                JOIN repair_items i USING(token,collection)
                WHERE pair=? AND selection IS ? AND side=? AND threshold=? AND execute
                AND status IN ('queued','ready','uploading','uploaded','deleting','conflict')""",
                (pair_id, collection, side, threshold)).fetchone()[0]
            if totals['pending']:
                notes.append('An earlier repair needs to be resumed.')
    return {**totals, 'notes': notes, 'samples': samples, 'errors': errors, 'account': acc.get('name', acc_id),
            'side': side, 'collection': collection or 'all', 'threshold': threshold,
            'complete': complete, 'continuation': None if complete else token}
