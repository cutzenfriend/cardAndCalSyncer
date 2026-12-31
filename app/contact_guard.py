"""Contact-only safety filter for the pinned vdirsyncer 0.20.0 subprocess."""
from contextlib import contextmanager
import importlib
import hashlib
import json
import os
import sys
import re
from pathlib import Path

from enrich import parse_item

engine = importlib.import_module("vdirsyncer.sync")


def digest(*values):
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def etag_markers(saved, uid, kinds):
    return {key for kind in kinds if (key := digest('etag-v1', kind, uid)) in saved}


def inventory(a, b, kinds, local=False):
    # Snapshot before rollback: the planner may produce no action at all for
    # a reused UID, or Update / ResolveConflict rather than Upload.
    status = a.status.parent
    previous, current = list(status.iter_old()), list(status.iter_new())
    result = []
    for side, kind in zip((a, b), kinds):
        old = {uid: m for uid in previous if (m := side.status.get(uid))}
        new = {uid: m for uid in current if (m := side.status.get_new(uid))}
        if local:
            # Metadata from SQLite is detached. Compare replacements without
            # pictures while keeping the on-disk status and ETags intact.
            for records in (old, new):
                for meta in records.values():
                    meta.hash = side.shared_hash(meta.hash)
        result.append((kind, old, new, side))
    return result


def candidate(old, uid, meta):
    # A provider may reuse another card's UID. An unchanged card, however,
    # must not be held just because a duplicate was removed alongside it.
    prior = old.get(uid)
    return not prior or prior.href != meta.href or prior.hash != meta.hash


def replacements(books, recent, full=None):
    blocked = set()
    for index, (kind, old, new, side) in enumerate(books):
        _, peer_old, peer_new, _ = books[1 - index]
        owners = {m.href: uid for uid, m in old.items() if m.href}
        current_hrefs = {m.href for m in new.values() if m.href}
        by_hash, by_title = {}, {}
        # A photo-only change can hide UID reuse in the projection.
        # Select candidates by full content, then match shared fields.
        _, prior, current, _ = (full or books)[index]
        for uid, meta in new.items():
            previous = owners.get(meta.href)
            if previous is not None and previous != uid:
                blocked.update((previous, uid))
            if not candidate(prior, uid, current[uid]):
                continue
            by_hash.setdefault(meta.hash, set()).add(uid)
            if recent:
                title, _ = parse_item(side.get_item_cache(uid).raw)
                if title:
                    by_title.setdefault(title, set()).add(uid)
        for uid in old.keys() - new.keys():
            if old[uid].href in current_hrefs:
                continue
            matches = set(by_hash.get(old[uid].hash, ()))
            # vdirsyncer 0.20.0 updates the destination etag but may retain
            # its pre-update hash. Also check the unchanged peer snapshot.
            before, after = peer_old.get(uid), peer_new.get(uid)
            # A fresh ETag alone does not mean the card's content changed.
            if before and after:
                if before.hash == after.hash:
                    matches.update(by_hash.get(after.hash, ()))
                elif full and not side.projection(prior[uid].hash):
                    # No historical shared fields and the peer changed too.
                    # Its current content cannot rule out any replacement.
                    for candidates in by_hash.values():
                        matches.update(candidates)
            if not matches and recent:
                matches = {ident for title, ids in by_title.items()
                           if digest(kind, uid, title) in recent for ident in ids}
            if matches:
                blocked.add(uid)
                blocked.update(matches)
    return blocked


def equivalent_to_stable_peer(full, index, uid):
    # vdirsyncer 0.20 may have committed the target ETag with the old hash.
    # Require both fresh cards and independent evidence from the other book.
    from card_compare import differences
    _, old, new, side = full[index]
    _, peer_old, peer_new, peer = full[1 - index]
    before, after = peer_old.get(uid), peer_new.get(uid)
    if not (old[uid].hash and before and after and before.hash and
            before.href == after.href and before.etag == after.etag and before.hash == after.hash):
        return False
    left, right = side.get_item_cache(uid), peer.get_item_cache(uid)
    return (left.uid == right.uid == uid and left.hash == new[uid].hash and right.hash == after.hash
            and not differences(left.raw, right.raw, cross_book=True, photo_policy='local'))


def reviewed_content(uid, kind, href, value):
    # The second key lets a later quarantine invalidate grants without
    # recovering any earlier UID or href from the opaque guard file.
    return {digest('etag-return-v1', uid, kind, href, value),
            digest('etag-reviewed-v1', kind, value)}


def content_owner(uid, kind, href, value):
    return digest('hold-owner-v1', kind, value, uid, href)


def content_origin(saved, uid, kind, href, value):
    # Never infer ownership from the current inventory: the original card
    # may have disappeared. Unknown pre-upgrade keys remain unowned.
    if digest(kind, 'content', value) not in saved:
        return 'new'
    if digest('etag-revoked-v1', kind, value) in saved:
        return 'foreign'
    if content_owner(uid, kind, href, value) in saved:
        return 'own'
    if digest('hold-tracked-v1', kind, value) in saved:
        return 'foreign'
    return 'unknown'


def owns_grant(saved, uid, kind, old, new, value):
    return (uid in old and uid in new and old[uid].href and old[uid].href == new[uid].href
            and reviewed_content(uid, kind, old[uid].href, value) <= saved
            and content_origin(saved, uid, kind, old[uid].href, value) == 'own')


def quarantine(books, saved, blocked, linked=()):
    # Rollback removes the replacement from vdirsyncer's status. Remember
    # provider-local resource and content fingerprints independently of it.
    for kind, old, new, _ in books:
        for uid, meta in new.items():
            if digest(uid) in saved or (meta.href and digest(kind, "href", meta.href) in saved):
                blocked.add(uid)
        present = {meta.hash for uid, meta in new.items() if uid in blocked}
        returning = {}
        for uid, meta in new.items():
            if not candidate(old, uid, meta):
                continue
            value = meta.hash
            if digest(kind, 'content', value) not in saved:
                continue
            if digest('etag-reviewed-v1', kind, value) in saved:
                if uid not in linked and owns_grant(saved, uid, kind, old, new, value):
                    returning[uid] = value
                else:
                    blocked.add(uid)
            elif value not in present:
                blocked.add(uid)
        if returning:
            held_values = {records[u].hash for records in (old, new) for u in blocked.intersection(records)}
            blocked.update(u for u, value in returning.items() if value in held_values)

    keys = {digest(uid) for uid in blocked}
    for kind, old, new, _ in books:
        for records in (old, new):
            for uid in blocked.intersection(records):
                meta = records[uid]
                if meta.href:
                    keys.add(digest(kind, "href", meta.href))
                keys.add(digest(kind, "content", meta.hash))
    return keys


def etag_provenance(books, saved, blocked, etags, overlapping, kinds):
    # Check both snapshots, even unchanged hashes that quarantine ignores.
    # Persist collisions before another held identity can disappear.
    fresh = {u for u in etags if not etag_markers(saved, u, kinds)}
    overlapping.update(u for u in etags if digest('etag-overlap-v1', u) in saved
                       or (u in fresh and digest(u) in saved))
    origins = set()
    owners = {}
    for kind, old, new, _ in books:
        for records in (old, new):
            for uid in blocked.intersection(records):
                meta = records[uid]
                identity = uid, meta.href
                owner = owners.setdefault((kind, meta.hash), identity)
                if owner != identity:
                    overlapping.update({uid, owner[0]} & etags)
                origin = content_origin(saved, uid, kind, meta.href, meta.hash)
                origins.add((uid, kind, meta.href, meta.hash, origin))
                if uid in etags and (origin == 'foreign' or
                        (origin == 'unknown' and (uid in fresh or digest('etag-isolated-v1', uid) in saved)) or
                        (uid in fresh and digest(kind, 'href', meta.href) in saved)):
                    overlapping.add(uid)
        overlapping.update(u for u in etags if u in old and u in new and old[u].href != new[u].href)
    # Only an isolated repeat hold may retain its own grants. Wait until
    # both books and both hash representations have been checked for overlap.
    # A legacy hold may retain proven fingerprints without being promoted
    # to an isolated hold. Never assign an owner to a pre-existing key.
    isolated = etags - overlapping
    keys = ({digest('etag-isolated-v1', u) for u in fresh & isolated}
            | {digest('etag-overlap-v1', u) for u in overlapping})
    for uid, kind, href, value, origin in origins:
        if origin == 'new':
            keys.add(digest('hold-tracked-v1', kind, value))
            if uid in isolated and href:
                keys.add(content_owner(uid, kind, href, value))
        elif origin == 'foreign' or (uid not in isolated and origin == 'own'):
            keys.add(digest('etag-revoked-v1', kind, value))
    return keys


def guard_path(root, pair, p, mapping):
    key = digest(pair, [p['a'], p['b']], mapping[:3])
    return Path(root) / 'contact-guard' / (key + '.json')


def load_guard(path):
    data = json.loads(path.read_text())
    if not isinstance(data, list) or not data or not all(
            isinstance(x, str) and re.fullmatch(r"[0-9a-f]{64}", x) for x in data):
        raise ValueError("Invalid contact guard file")
    return set(data)


def command(cfg, pair, collection, db, env, root):
    p = cfg["pairs"][pair]
    policy = p.get('photo_policy', 'sync')
    if p.get("service") != "contacts":
        if policy != 'sync':
            raise ValueError('Photo policy requires a contact pair')
        return None
    accounts = [p["a"], p["b"]]
    kinds = [cfg["accounts"][key].get("kind") for key in accounts]
    from confgen import mapping_dirconf
    mapping = next(c for c in p["collections"] if c[0] == collection)
    path = guard_path(root, pair, p, mapping)
    mirror = mapping_dirconf(mapping, p)[0] != "both"
    if mirror:
        if not path.exists():
            return None
    else:
        if policy not in ('sync', 'local'):
            raise ValueError('Invalid photo policy')
        if set(kinds) != {"icloud", "google"}:
            if policy == 'local':
                raise ValueError('Local contact photos require iCloud and Google accounts')
            return None
        env['CACS_GUARD_PHOTO_POLICY'] = policy
    env["CACS_GUARD_MIRROR"] = "1" if mirror else "0"
    env["CACS_GUARD_KINDS"] = json.dumps(kinds)
    env["CACS_GUARD_PATH"] = str(path)
    rows = [] if mirror else db.contact_creations(pair, collection)
    env["CACS_GUARD_RECENT"] = json.dumps([digest(*row) for row in rows])
    return [sys.executable, os.path.abspath(__file__)]


@contextmanager
def protect(path=None, recent=None, kinds=("icloud", "google"), mirror=False, photo_policy="sync"):
    # sync() materializes the full plan inside its status transaction before
    # the first write. Restore the previous status for both halves together.
    from linked_sync import linked_sync, without_photo
    if photo_policy not in ('sync', 'local'):
        raise ValueError('Invalid photo policy')
    local = not mirror and photo_policy == "local"
    original = engine._get_actions
    held = set()
    saved = load_guard(path) if mirror or (path and path.exists()) else set()

    @contextmanager
    def pending_put(link):
        # Persist before the request: even a killed subprocess or lost response
        # must leave both physical identities held on the next run.
        if path is None:
            yield
            return
        from dup_local import atomic
        keys = {digest(ref['uid']) for ref in link.values()}
        keys.update(digest(kind, 'href', ref['href']) for kind, ref in link.items())
        current = load_guard(path) if path.exists() else set()
        if current != saved or keys & saved:
            raise ValueError('Linked contact guard changed or already held')
        saved.update(keys)
        atomic(path, json.dumps(sorted(saved)).encode())
        yield
        # Only the verified PUT that created this hold can release it. Never
        # restore a stale snapshot over other quarantines or a changed guard.
        if load_guard(path) != saved:
            raise ValueError('Contact guard changed during linked update')
        atomic(path, json.dumps(sorted(current)).encode() if current else None)
        saved.difference_update(keys)

    def plan(a, b):
        actions = list(original(a, b))
        etag_keys, etag_blocked, refresh = set(), set(), set()
        if mirror:
            # Only freeze explicitly selected identities, not similar contacts.
            # Roll back even when the planner emitted no action for that UID.
            status = a.status.parent
            blocked = {uid for uid in set(status.iter_old()).union(status.iter_new())
                       if digest(uid) in saved}
            keys = set()
        else:
            books = inventory(a, b, kinds, local)
            full = inventory(a, b, kinds) if local else None
            blocked = replacements(books, recent or set(), full)
            if saved:
                # The marked card may be gone, leaving only its peer or old status.
                uids = {uid for _, old, new, _ in books for records in (old, new) for uid in records}
                aliases = {link['google']['uid']: link['icloud']['uid'] for link in links}
                for uid in uids | aliases.keys():
                    if markers := etag_markers(saved, uid, kinds):
                        etag_blocked.add(aliases.get(uid, uid))
                        etag_keys.update(markers)
            if local:
                # Only after both fresh reads can we distinguish a stale 0.20
                # destination hash from a silent edit. Linked cards already
                # enforce strict ETags in prepare_new_status. No provider write
                # is needed: the pending status contains both fresh hashes.
                for index, (kind, old, new, _) in enumerate(full):
                    for uid in old.keys() & new.keys():
                        prior, current = old[uid], new[uid]
                        if (prior.href != current.href or prior.etag != current.etag
                                or prior.hash == current.hash):
                            continue
                        if equivalent_to_stable_peer(full, index, uid):
                            refresh.add(uid)
                        else:
                            etag_blocked.add(uid)
                            etag_keys.add(digest('etag-v1', kind, uid))
                # A photo transfer can be the only evidence of UID reuse.
                blocked.update(replacements(full, recent or set()))
            # The translated inventory retains both hrefs, but the original
            # Google UID is no longer visible to quarantine().
            blocked.update(link['icloud']['uid'] for link in links
                           if digest(link['google']['uid']) in saved)
            # A review may release ETag keys, never an independent UID hold.
            # Retain evidence from the planner before adding ETag holds.
            overlapping = blocked & etag_blocked
            blocked.update(etag_blocked)
            linked = {link['icloud']['uid'] for link in links}
            keys = quarantine(books, saved, blocked, linked)
            if local:
                # Preserve compatibility with pre-policy content holds.
                keys.update(quarantine(full, saved, blocked, linked))
            if blocked:
                keys.update(etag_provenance(books + (full or []), saved, blocked,
                                            etag_blocked, overlapping, kinds))
        if etag_keys and not path:
            raise ValueError('Cannot persist contact ETag hold')
        keys.update(etag_keys)
        new_etags = etag_keys - saved
        if path and keys - saved:
            previous = saved.copy()
            saved.update(keys)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            with tmp.open("w") as f:
                json.dump(sorted(saved), f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            if not etag_keys or any(digest(uid) not in previous for uid in blocked - etag_blocked):
                print("warning: New contact UID loop detected; affected cards held for review.",
                      file=sys.stderr, flush=True)
        if etag_keys:
            prefix = 'New contact ETag hold' if new_etags else 'Contact ETag hold'
            print(f'warning: {prefix}: {len(etag_keys)} provider record(s) changed without a new ETag; '
                  'held for review. Open Duplicates and scan this mapping.', file=sys.stderr, flush=True)
        held.update(action.ident for action in actions if action.ident in blocked)
        for uid in blocked:
            a.status.parent.rollback(uid)
        for action in actions:
            if action.ident in held or action.ident in refresh:
                continue
            if local and isinstance(action, (engine.Update, engine.ResolveConflict)):
                left, right = (side.status.get_new(action.ident) for side in (a, b))
                if a.shared_hash(left.hash) == b.shared_hash(right.hash):
                    continue
                if isinstance(action, engine.ResolveConflict):
                    # A legacy full hash cannot tell us whether only a picture
                    # changed. Never let the configured winner discard an edit.
                    for side in (a, b):
                        old = side.status.get(action.ident)
                        if old and not side.projection(old.hash):
                            raise ValueError('Unknown contact photo baseline; review conflict')
            if local and isinstance(action, engine.Upload):
                # Upload records item.hash directly as the destination hash.
                action.item = without_photo(action.item)
                action.dest.storage.remember(action.item)
            yield action

    engine._get_actions = plan
    try:
        with linked_sync(engine, None if mirror else path, kinds, pending_put,
                         local=local) as links:
            yield held
    finally:
        engine._get_actions = original


if __name__ == "__main__":
    from vdirsyncer.cli import app
    path = Path(os.environ.pop("CACS_GUARD_PATH"))
    recent = set(json.loads(os.environ.pop("CACS_GUARD_RECENT")))
    sys.argv[0] = "vdirsyncer"
    with protect(path, recent, json.loads(os.environ.pop("CACS_GUARD_KINDS")),
                 photo_policy=os.environ.pop("CACS_GUARD_PHOTO_POLICY", "sync"),
                 mirror=os.environ.pop("CACS_GUARD_MIRROR", "0") == "1") as held:
        try:
            app()
        finally:
            if held:
                print(f"warning: Contact UID guard held {len(held)} action(s); "
                      "review before clearing any sync state.", file=sys.stderr)
