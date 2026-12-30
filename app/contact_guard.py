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


def replacements(a, b, actions, recent, kinds):
    """Find a disappearing identity paired with an apparent new card.

    Compare resources *within* a provider, never compare hrefs across providers.
    vdirsyncer hashes the normalized card without UID and revision metadata.
    """
    blocked = set()
    for source, other, kind in ((a, b, kinds[0]), (b, a, kinds[1])):
        missing = {}
        for action in actions:
            uid = action.ident
            if isinstance(action, (engine.Delete, engine.Upload)):
                old = source.status.get(uid)
                if old and not source.status.get_new(uid) and other.status.get_new(uid):
                    missing[uid] = old
        if not missing:
            continue
        by_href, by_hash, by_title = {}, {}, {}
        for action in actions:
            if not isinstance(action, engine.Upload) or action.dest is not other:
                continue
            new = source.status.get_new(action.ident)
            if new.href:
                by_href[new.href] = {action.ident}
            by_hash.setdefault(new.hash, set()).add(action.ident)
            title, _ = parse_item(action.item.raw)
            if title:
                by_title.setdefault(title, set()).add(action.ident)
        for uid, old in missing.items():
            # Prefer the same resource over matching content or activity hints.
            # A matching name alone is never sufficient: the exact old UID must
            # have just been uploaded and now be missing on that side.
            matches = by_href.get(old.href) or by_hash.get(old.hash)
            if not matches and recent:
                matches = {ident for title, ids in by_title.items()
                           if digest(kind, uid, title) in recent for ident in ids}
            if matches:
                blocked.add(uid)
                blocked.update(matches)
    return blocked


def command(cfg, pair, collection, db, env, root):
    p = cfg["pairs"][pair]
    if p.get("service") != "contacts":
        return None
    accounts = [p["a"], p["b"]]
    kinds = [cfg["accounts"][key].get("kind") for key in accounts]
    if set(kinds) != {"icloud", "google"}:
        return None
    from confgen import mapping_dirconf
    mapping = next(c for c in p["collections"] if c[0] == collection)
    if mapping_dirconf(mapping, p)[0] != "both":
        return None
    env["CACS_GUARD_KINDS"] = json.dumps(kinds)
    key = digest(pair, accounts, mapping[:3])
    env["CACS_GUARD_PATH"] = str(Path(root) / "contact-guard" / (key + ".json"))
    rows = db.contact_creations(pair, collection)
    env["CACS_GUARD_RECENT"] = json.dumps([digest(*row) for row in rows])
    return [sys.executable, os.path.abspath(__file__)]


@contextmanager
def protect(path=None, recent=None, kinds=("icloud", "google")):
    # sync() materializes the full plan inside its status transaction before
    # the first write. Restore the previous status for both halves together.
    original = engine._get_actions
    held = set()
    saved = set()
    if path and path.exists():
        data = json.loads(path.read_text())
        if not isinstance(data, list) or not data or not all(
                isinstance(x, str) and re.fullmatch(r"[0-9a-f]{64}", x) for x in data):
            raise ValueError("Invalid contact guard file")
        saved.update(data)

    def plan(a, b):
        actions = list(original(a, b))
        blocked = replacements(a, b, actions, recent or set(), kinds)
        keys = {digest(uid) for uid in blocked}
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
        held.update(blocked)
        held.update(act.ident for act in actions if digest(act.ident) in saved)
        for action in actions:
            if action.ident in held:
                action.rollback(a, b)
            else:
                yield action

    engine._get_actions = plan
    try:
        yield held
    finally:
        engine._get_actions = original


if __name__ == "__main__":
    from vdirsyncer.cli import app
    path = Path(os.environ.pop("CACS_GUARD_PATH"))
    recent = set(json.loads(os.environ.pop("CACS_GUARD_RECENT")))
    sys.argv[0] = "vdirsyncer"
    with protect(path, recent, json.loads(os.environ.pop("CACS_GUARD_KINDS"))) as held:
        try:
            app()
        finally:
            if held:
                print(f"warning: Contact UID guard held {len(held)} action(s); "
                      "review before clearing any sync state.", file=sys.stderr)
