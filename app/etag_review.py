"""One-shot review of an isolated contact ETag hold."""
from collections import Counter, defaultdict
from contextlib import closing
import json
import secrets
import sqlite3
import time

from vdirsyncer.vobject import Item

import confgen
from card_compare import differences
from contact_guard import content_origin, digest, etag_markers, load_guard, reviewed_content
from dup_cards import LOCAL, Invalid, parse, require, require_compatible
from dup_state import preview_fields
from dup_local import atomic
from dup_write import check_saved_protection, matches, readback, version
from link_review import missing_endpoint
from linked_sync import check_card, linked_item, without_photo


def _hashes(card, policy):
    item = Item(card['raw'])
    return {item.hash, without_photo(item).hash} if policy == 'local' else {item.hash}


def _collisions(rows, kinds, status, guard, policy):
    # A legacy guard doesn't record who contributed a content key. Refuse
    # release when another held, missing or newly introduced identity could
    # own the same content, including a match without provider-local photos.
    owners = defaultdict(set)
    current = {(c['book'], c['uid']) for c in rows}
    for uid, row in status.items():
        for i, kind in enumerate(kinds):
            if ((kind, uid) not in current or digest(uid) in guard
                    or digest(kind, 'href', row[i+1]) in guard):
                owners[kind, row[i+3]].add(uid)
    for c in rows:
        kind, uid = c['book'], c['uid']
        old = status.get(uid)
        if (old and old[kinds.index(kind)+1] == c['href'] and digest(uid) not in guard
                and digest(kind, 'href', c['href']) not in guard):
            continue
        if c['raw']:
            for value in _hashes(c, policy):
                owners[kind, value].add(uid)
    return {uid for ids in owners.values() if len(ids) > 1 for uid in ids}


def _plans(local, rows, links, policy):
    if not local.guard.exists() or not local.status.is_file() or policy not in ('sync', 'local'):
        return
    if links and missing_endpoint(links, rows):
        return
    pair = local.pairs[local.scope[0]]
    mapping, = [m for m in pair['collections'] if m[0] == local.scope[1]]
    direction, conflict = confgen.mapping_dirconf(mapping, pair)
    if direction != 'both' or conflict not in ('a wins', 'b wins'):
        return
    source = int(conflict == 'b wins')
    winner = local.kinds[source]
    revision = local.guard_revision()
    guard = load_guard(local.guard)
    with closing(local.connect()) as db:
        status = local.review_status(db)
    try:
        ambiguous = _collisions(rows, local.kinds, status, guard, policy)
    except ValueError:
        return
    linked = {ref['uid'] for link in links for ref in link.values()}
    reserved = {(k, ref['href']) for link in links for k, ref in link.items()}
    owners = Counter((k, href) for row in status.values() for k, href in zip(local.kinds, row[1:3]))
    counts = Counter((c['book'], c['href']) for c in rows)
    grouped = defaultdict(list)
    for c in rows:
        grouped[c['uid']].append(c)
    for uid, cards in grouped.items():
        old = status.get(uid)
        markers = etag_markers(guard, uid, local.kinds)
        if (not markers or uid in linked or uid in ambiguous or digest('etag-overlap-v1', uid) in guard
                or not old or not all(old) or len(cards) != 2):
            continue
        by_book = {c['book']: c for c in cards}
        if by_book.keys() != set(local.kinds):
            continue
        endpoints = [by_book[k] for k in local.kinds]
        locations = list(zip(local.kinds, old[1:3]))
        keys = markers | {digest(uid)} | {digest(k, 'href', h) for k, h in locations}
        if not keys <= guard or any(by_book[k]['href'] != h or (k, h) in reserved or
                                    owners[k, h] != 1 or counts[k, h] != 1 for k, h in locations):
            continue
        try:
            versions = [version(c) for c in endpoints]
            for c in endpoints:
                require(c['raw'] and not c.get('unsupported'))
                check_card(Item(c['raw']), uid)
                require_compatible([parse(c['raw'])])
        except ValueError:
            continue
        # A scan may precede the next sync. Check both photo representations
        # against persisted ownership here too, including on confirmation.
        isolated = digest('etag-isolated-v1', uid)
        forbidden = {'foreign', 'unknown'} if isolated in guard else {'foreign'}
        if any(content_origin(guard, uid, c['book'], c['href'], value) in forbidden
               for c in endpoints for value in _hashes(c, policy)):
            continue
        src, dst = endpoints[source], endpoints[1-source]
        delta = differences(src['raw'], dst['raw'], cross_book=True, photo_policy=policy)
        planned = None
        allowed = not dst['protected']
        if delta and allowed:
            try:
                planned = linked_item(Item(src['raw']), Item(dst['raw']), policy == 'local')
            except ValueError:
                allowed = False
        identity = digest(local.scope, local.guard.name, old, revision, versions, winner,
                          policy, [c['protected'] for c in endpoints])
        entry = dict(id=identity, winner=winner, can_resolve=allowed, can_accept=bool(delta))
        if isolated in guard:
            keys.add(isolated)
        else:
            entry['legacy'] = True
        if allowed or delta:
            yield uid, entry, endpoints, planned, delta, status, guard, keys, revision


def options(local, rows, links, policy):
    try:
        return {uid: entry for uid, entry, *_ in _plans(local, rows, links, policy)}
    except (Invalid, sqlite3.Error, OSError):
        return {}  # Diagnosis remains available without usable planner state.


def _authorize(service, action, data, identity, fingerprint):
    with service.db() as db:
        db.execute('CREATE TABLE IF NOT EXISTS etag_previews('
                   'token TEXT PRIMARY KEY, created REAL, identity TEXT, fingerprint TEXT)')
        now = time.time()
        db.execute('DELETE FROM etag_previews WHERE created <= ?', (now - 300,))
        if action == 'etag_preview':
            token = secrets.token_hex(32)
            db.execute('INSERT INTO etag_previews VALUES (?,?,?,?)', (token, now, identity, fingerprint))
            return token
        require(action == 'etag_resolve' and data.get('confirm') is True, 'Explicit confirmation required.')
        used = db.execute('DELETE FROM etag_previews WHERE token=? AND fingerprint=? AND created<=?',
                          (data.get('token'), fingerprint, now))
        require(used.rowcount == 1, 'Review changed or expired. Scan again.')
        db.execute('DELETE FROM etag_previews WHERE identity=?', (identity,))


def _preview(endpoints, policy, winner, accept, delta):
    names = {'icloud': 'iCloud', 'google': 'Google'}
    src, dst = sorted(endpoints, key=lambda c: c['book'] != winner)
    if accept:
        summary = 'Accept these differences as provider formats locally. Neither provider will change.'
    elif delta:
        summary = f"Update {names[dst['book']]} from {names[winner]}."
    else:
        summary = 'Cards agree. Refresh local status only.'
    changes = list(delta)
    skip = LOCAL.copy()
    if policy == 'local':
        skip.add('PHOTO')
        changes.append('Keep photos separate.')
    left, right = [Counter(f for f in parse(c['raw']) if f[0] not in skip) for c in (src, dst)]
    for c, a, b in ((src, left, right), (dst, right, left)):
        changes.extend(f"{names[c['book']]}: {value}" for value in preview_fields(a, b))
    return dict(summary=summary, changes=changes or ['No shared fields differ.'])


async def review(service, local, rows, targets, binding, action, data, books):
    mode = data.get('mode')
    require(mode in ('winner', 'accept') and (data.get('pair'), data.get('collection')) == local.scope)
    require(not any(service.blocked(*scope) for scope in targets), 'Resume the unfinished operation first.')
    policy = local.pairs[local.scope[0]].get('photo_policy', 'sync')
    links = local.links()
    for plan in _plans(local, rows, links, policy):
        uid, entry, endpoints, planned, delta, status, guard, keys, revision = plan
        if entry['id'] == data.get('id'):
            break
    else:
        raise Invalid('ETag hold changed or unavailable. Scan again.')
    accept = mode == 'accept'
    require(entry['can_accept' if accept else 'can_resolve'], 'Contact cannot be released this way.')
    fingerprint = digest(binding, targets, entry, mode, links, sorted(guard), status)
    if entry.get('legacy') and action == 'etag_resolve':
        require(data.get('confirm_legacy') is True, 'Separate legacy UID hold confirmation required.')
    token = _authorize(service, action, data, entry['id'], fingerprint)
    if token:
        preview = _preview(endpoints, policy, entry['winner'], accept, delta)
        if entry.get('legacy'):
            preview['summary'] += (' Warning: legacy UID hold may overlap and will also be released, '
                                   'verify same person and native UID in both books.')
        return dict(token=token, **preview)

    # Bind the reviewed preimages, including the version about to be lost.
    grants = set()
    for c in sorted(endpoints, key=lambda c: c['book'] != entry['winner']):
        fresh = await readback(books[c['book']], c)
        require(version(fresh) == version(c), 'Contact changed. Scan again.')
        for value in _hashes(c, policy):
            if content_origin(guard, uid, c['book'], c['href'], value) == 'own':
                grants.update(reviewed_content(uid, c['book'], c['href'], value))
    if not accept and planned is not None:
        i = 1 - local.kinds.index(entry['winner'])
        dst, src = endpoints[i], endpoints[1-i]
        check_saved_protection(service, local.scope, [dst])
        with closing(local.connect()) as db:
            require(local.review_status(db) == status and local.links() == links and
                    load_guard(local.guard) == guard and local.guard_revision() == revision,
                    'Mapping changed. Scan again.')
            old_hash = status[uid][3+i]
            prior = {old_hash}
            if policy == 'local' and db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='photo_projection'").fetchone():
                prior.update(row[0] for row in db.execute(
                    'SELECT shared_hash FROM photo_projection WHERE full_hash=?', (old_hash,)))
        before = [{k: c[k] for k in ('book', 'uid', 'href', 'etag', 'raw')} for c in endpoints]
        backup = dict(scope=local.scope, binding=binding, winner=entry['winner'], before=before)
        atomic(service.root / f"etag-{data['token']}.json", json.dumps(backup).encode())
        try:
            storage = books[dst['book']]
            # Backup and initial reads can take time. Revalidate the source
            # first, leaving no intervening await between target check and PUT.
            require(version(await readback(books[src['book']], src)) == version(src))
            require(version(await readback(storage, dst)) == version(dst))
            written = await storage.update(dst['href'], planned, dst['etag'])
            actual = await readback(storage, dst)
            require(version(actual)[0] == written and written != dst['etag'] and matches(planned.raw, actual))
            require(version(await readback(books[src['book']], src)) == version(src))
        except Exception:
            raise Invalid('Cannot verify contact update. Hold retained; scan again.') from None
        # A successful PUT alone cannot establish ownership of an old
        # fingerprint. Match this side's status (same UID and href) only.
        for value in _hashes(actual, policy) & prior:
            if content_origin(guard, uid, dst['book'], dst['href'], value) == 'own':
                grants.update(reviewed_content(uid, dst['book'], dst['href'], value))
        endpoints[i] = actual
    local.release_link(uid, endpoints, status, links, guard, keys, revision, grants=grants)
    if accept:
        return dict(summary='Accepted provider formats locally. Neither provider changed.')
    return dict(summary='Contact updated and released.' if planned else 'Released without provider changes.')
