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


def inventory(a, b, kinds):
    # Snapshot before rollback: the planner may produce no action at all for
    # a reused UID, or Update / ResolveConflict rather than Upload.
    status = a.status.parent
    previous, current = list(status.iter_old()), list(status.iter_new())
    result = []
    for side, kind in zip((a, b), kinds):
        old = {uid: m for uid in previous if (m := side.status.get(uid))}
        new = {uid: m for uid in current if (m := side.status.get_new(uid))}
        result.append((kind, old, new, side))
    return result


def candidate(old, uid, meta):
    # A provider may reuse another card's UID. An unchanged card, however,
    # must not be held just because a duplicate was removed alongside it.
    prior = old.get(uid)
    return not prior or prior.href != meta.href or prior.hash != meta.hash


def replacements(books, recent):
    blocked = set()
    for index, (kind, old, new, side) in enumerate(books):
        _, peer_old, peer_new, _ = books[1 - index]
        owners = {m.href: uid for uid, m in old.items() if m.href}
        current_hrefs = {m.href for m in new.values() if m.href}
        by_hash, by_title = {}, {}
        for uid, meta in new.items():
            previous = owners.get(meta.href)
            if previous is not None and previous != uid:
                blocked.update((previous, uid))
            if not candidate(old, uid, meta):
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
            if before and after and before.hash == after.hash:
                matches.update(by_hash.get(after.hash, ()))
            if not matches and recent:
                matches = {ident for title, ids in by_title.items()
                           if digest(kind, uid, title) in recent for ident in ids}
            if matches:
                blocked.add(uid)
                blocked.update(matches)
    return blocked


def quarantine(books, saved, blocked):
    # Rollback removes the replacement from vdirsyncer's status. Remember
    # provider-local resource and content fingerprints independently of it.
    for kind, old, new, _ in books:
        for uid, meta in new.items():
            if digest(uid) in saved or (meta.href and digest(kind, "href", meta.href) in saved):
                blocked.add(uid)
        present = {meta.hash for uid, meta in new.items() if uid in blocked}
        for uid, meta in new.items():
            if not candidate(old, uid, meta):
                continue
            value = meta.hash
            if value not in present and digest(kind, "content", value) in saved:
                blocked.add(uid)

    keys = {digest(uid) for uid in blocked}
    for kind, old, new, _ in books:
        for records in (old, new):
            for uid in blocked.intersection(records):
                meta = records[uid]
                if meta.href:
                    keys.add(digest(kind, "href", meta.href))
                keys.add(digest(kind, "content", meta.hash))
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
    if p.get("service") != "contacts":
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
    elif set(kinds) != {"icloud", "google"}:
        return None
    env["CACS_GUARD_MIRROR"] = "1" if mirror else "0"
    env["CACS_GUARD_KINDS"] = json.dumps(kinds)
    env["CACS_GUARD_PATH"] = str(path)
    rows = [] if mirror else db.contact_creations(pair, collection)
    env["CACS_GUARD_RECENT"] = json.dumps([digest(*row) for row in rows])
    return [sys.executable, os.path.abspath(__file__)]


@contextmanager
def protect(path=None, recent=None, kinds=("icloud", "google"), mirror=False):
    # sync() materializes the full plan inside its status transaction before
    # the first write. Restore the previous status for both halves together.
    from linked_sync import linked_sync
    original = engine._get_actions
    held = set()
    saved = load_guard(path) if mirror or (path and path.exists()) else set()

    @contextmanager
    def pending_put(link):
        # Persist before the request: even a killed subprocess or lost response
        # must leave both physical identities held on the next run.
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
        if mirror:
            # Only freeze explicitly selected identities, not similar contacts.
            # Roll back even when the planner emitted no action for that UID.
            status = a.status.parent
            blocked = {uid for uid in set(status.iter_old()).union(status.iter_new())
                       if digest(uid) in saved}
            keys = set()
        else:
            books = inventory(a, b, kinds)
            blocked = replacements(books, recent or set())
            # The translated inventory retains both hrefs, but the original
            # Google UID is no longer visible to quarantine().
            blocked.update(link['icloud']['uid'] for link in links
                           if digest(link['google']['uid']) in saved)
            keys = quarantine(books, saved, blocked)
        if path and keys - saved:
            saved.update(keys)
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            with tmp.open("w") as f:
                json.dump(sorted(saved), f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            print("warning: New contact UID loop detected; affected cards held for review.",
                  file=sys.stderr, flush=True)
        held.update(action.ident for action in actions if action.ident in blocked)
        for uid in blocked:
            a.status.parent.rollback(uid)
        yield from (action for action in actions if action.ident not in held)

    engine._get_actions = plan
    try:
        with linked_sync(engine, None if mirror else path, kinds, pending_put) as links:
            yield held
    finally:
        engine._get_actions = original


if __name__ == "__main__":
    from vdirsyncer.cli import app
    path = Path(os.environ.pop("CACS_GUARD_PATH"))
    recent = set(json.loads(os.environ.pop("CACS_GUARD_RECENT")))
    sys.argv[0] = "vdirsyncer"
    with protect(path, recent, json.loads(os.environ.pop("CACS_GUARD_KINDS")),
                 mirror=os.environ.pop("CACS_GUARD_MIRROR", "0") == "1") as held:
        try:
            app()
        finally:
            if held:
                print(f"warning: Contact UID guard held {len(held)} action(s); "
                      "review before clearing any sync state.", file=sys.stderr)
