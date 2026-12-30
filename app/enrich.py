"""Best-effort enrichment: fetch changed items' content after a sync and parse
a human title + date for the activity feed.

vdirsyncer only logs an item's UID, never its title. So we look up the UID's
href in vdirsyncer's status DB, fetch the item from a server (reusing
vdirsyncer's own storage), and parse SUMMARY/DTSTART (calendar) or FN (contacts).

We prefer fetching from a CalDAV/CardDAV side (e.g. iCloud/Nextcloud) and avoid
Google when possible — the content is identical on both sides after a sync.
Everything here is wrapped so it can never break a sync.
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from collections import Counter
from typing import Any

import aiohttp

from calendar_data import describe
from db import Database
from store import storage_name, vpair_name

log = logging.getLogger("cacs.enrich")

STATUS_PATH = "/data/status"
MAX_ITEMS = 200          # cap work per run
ICLOUD_CAL_URL = "https://caldav.icloud.com/"
ICLOUD_CARD_URL = "https://contacts.icloud.com/"


# --- parsing (offline, fully testable) -------------------------------------
def _unfold(raw: str) -> str:
    return re.sub(r"\r?\n[ \t]", "", raw or "")


def _field(text: str, name: str) -> str | None:
    m = re.search(rf"(?im)^{name}(?:;[^:\r\n]*)?:(.*)$", text)
    return m.group(1).strip() if m else None


def parse_item(raw: str, zone: str = "Europe/Berlin") -> tuple[str | None, str | None]:
    """Return (title, subtitle) from an iCal/vCard payload."""
    if (raw or "").lstrip().upper().startswith("BEGIN:VCARD"):
        return _field(_unfold(raw), "FN"), None
    return describe(raw, zone)


# --- status / cache readers ------------------------------------------------
def _hrefs(pair_id: str, collection: str, uid: str) -> tuple[str | None, str | None]:
    # status items live under the mapping's own vdirsyncer pair name now
    path = os.path.join(STATUS_PATH, vpair_name(pair_id, collection), collection + ".items")
    if not os.path.exists(path):
        return (None, None)
    con = None
    try:
        # Read-only + short busy timeout: never take a write lock on vdirsyncer's
        # status DB and never leave it locked for the next sync. Always close.
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        con.row_factory = sqlite3.Row
        row = con.execute("SELECT href_a, href_b FROM status WHERE ident=?", (uid,)).fetchone()
        return (row["href_a"], row["href_b"]) if row else (None, None)
    except Exception:
        return (None, None)
    finally:
        if con is not None:
            con.close()


def _collection_deltas(pair_id: str) -> dict[str, tuple[dict, dict]]:
    """{collection_short: (a_delta, b_delta)} from the collections cache."""
    path = os.path.join(STATUS_PATH, pair_id + ".collections")
    out: dict[str, tuple[dict, dict]] = {}
    try:
        with open(path) as f:
            data = json.load(f)
        for entry in data.get("collections", []):
            name, sides = entry[0], entry[1]
            out[name] = (sides[0] or {}, sides[1] or {})
    except Exception:
        pass
    return out


def build_collection_config(account_id: str, acc: dict[str, Any], service: str,
                            delta: dict) -> dict[str, Any] | None:
    """Reconstruct the resolved per-collection storage config (base + cache delta),
    mirroring what vdirsyncer built at discover time. Works for DAV and Google.
    """
    is_cal = service == "calendar"
    kind = acc.get("kind", "caldav")
    if kind == "google":
        base = {
            "type": "google_calendar" if is_cal else "google_contacts",
            "token_file": f"{TOKEN_DIR}/{storage_name(account_id, service)}.token",
            "client_id": acc.get("client_id", "") or "",
            "client_secret": acc.get("client_secret", "") or "",
        }
    elif kind == "icloud":
        base = {"type": "caldav" if is_cal else "carddav",
                "url": ICLOUD_CAL_URL if is_cal else ICLOUD_CARD_URL,
                "username": acc.get("username", "") or "",
                "password": acc.get("password", "") or ""}
    else:  # generic caldav/carddav (Microsoft, Nextcloud, ...)
        base = {"type": "caldav" if is_cal else "carddav",
                "url": acc.get("cal_url" if is_cal else "card_url", "") or "",
                "username": acc.get("username", "") or "",
                "password": acc.get("password", "") or ""}
    full = {**base, **(delta or {})}
    # need at least a resolved url (DAV) or a collection (Google) to address it
    if not full.get("url") and not full.get("collection"):
        return None
    return full


TOKEN_DIR = "/data"


def _contact_links(cfg, pair_id, short):
    from dup_local import Local

    pair = cfg['pairs'][pair_id]
    if pair.get('service') != 'contacts':
        return {}
    index = {}
    for link in Local(cfg, (pair_id, short)).links():
        for kind, endpoint in link.items():
            index[endpoint['uid']] = index[kind, endpoint['href']] = link
    return index


def _logical_uid(links, kind, href, item):
    from linked_sync import check_card

    link = links.get((kind, href))
    if link:
        check_card(item, link[kind]['uid'])
        return link['icloud']['uid']
    # Neither physical UID is safe on an unbound resource.
    return None if item.uid in links else item.uid


# --- main entry ------------------------------------------------------------
async def enrich(store, db, items: list[dict[str, Any]], *, cfg: dict[str, Any] | None = None) -> None:
    """items: [{activity_id, pair_id, collection, uid}]. Never raises."""
    if not items:
        return
    if cfg is None:
        cfg = store.get()
    try:
        from vdirsyncer.cli.utils import storage_instance_from_config
    except Exception:
        log.warning("vdirsyncer storage API unavailable; skipping enrichment")
        return

    deltas_by_pair: dict[str, dict] = {}
    links_by_mapping = {}
    async with aiohttp.TCPConnector(limit_per_host=4) as conn:
        for it in items[:MAX_ITEMS]:
            try:
                pair_id = it["pair_id"]
                pair = cfg["pairs"].get(pair_id)
                if not pair:
                    continue
                svc = pair.get("service", "calendar")
                accs = cfg["accounts"]
                deltas = deltas_by_pair.setdefault(pair_id, _collection_deltas(pair_id))
                a_delta, b_delta = deltas.get(it["collection"], ({}, {}))
                href_a, href_b = _hrefs(pair_id, it["collection"], it["uid"])

                scope = pair_id, it['collection']
                if scope not in links_by_mapping:
                    links_by_mapping[scope] = _contact_links(cfg, *scope)
                links = links_by_mapping[scope]
                # Only use Google as a fallback for explicitly linked contacts.
                candidates = [
                    (pair["a"], accs.get(pair["a"], {}), a_delta, href_a),
                    (pair["b"], accs.get(pair["b"], {}), b_delta, href_b),
                ]
                candidates.sort(key=lambda side: side[1].get('kind') == 'google')
                for acc_id, acc, delta, href in candidates:
                    kind = acc.get('kind')
                    if kind == 'google' and it['uid'] not in links:
                        continue
                    sconf = build_collection_config(acc_id, acc, svc, delta)
                    if not sconf or not href:
                        continue
                    try:
                        storage = await storage_instance_from_config(sconf, create=False, connector=conn)
                        item, _etag = await storage.get(href)
                        if links and _logical_uid(links, kind, href, item) != it['uid']:
                            continue
                        title, sub = parse_item(item.raw, cfg.get("display_timezone", "Europe/Berlin"))
                    except Exception:
                        continue
                    if title:
                        db.set_activity_detail(it["activity_id"], title, sub)
                        break
            except Exception:
                continue  # best-effort per item


def _backfill(db, pair_id, short, legacy_keys, uid, title, subtitle):
    # Older adapters only expose collection + UID. For SQLite use the run as
    # the authority: activity labels and even the logged short may be wrong.
    if not isinstance(db, Database):
        return sum(db.set_titles_by_uid(key, uid, title, subtitle) for key in legacy_keys)
    keys = (legacy_keys + [None] * 3)[:3]
    with db._cursor() as cur:
        cur.execute(
            "UPDATE activities SET title=?, subtitle=CASE WHEN action='skip' "
            "AND subtitle IS NOT NULL AND subtitle<>'' THEN subtitle ELSE ? END "
            "WHERE ident=? AND (title IS NULL OR title='') AND EXISTS ("
            "SELECT 1 FROM runs r WHERE r.id=activities.run_id AND r.kind='sync' "
            "AND r.pair=? AND (r.collection=? OR (r.collection IS NULL "
            "AND activities.collection IN (?,?,?))))",
            (title, subtitle, uid, pair_id, short, *keys))
        return cur.rowcount


async def resolve(store, db, pair_id: str, collection: str | None = None) -> dict[str, Any]:
    """On-demand backfill: list a pair's collection(s) and fill activity titles
    by matching UID. Linked contacts also require a verified mapping and href.
    Prefer DAV and fall back to Google on failure. Never raises."""
    cfg = store.get()
    pair = cfg["pairs"].get(pair_id)
    if not pair:
        return {"resolved": 0, "errors": ["unknown pair"]}
    svc = pair.get("service", "calendar")
    accs = cfg["accounts"]
    deltas = _collection_deltas(pair_id)
    os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    try:
        from vdirsyncer.cli.utils import storage_instance_from_config
    except Exception:
        return {"resolved": 0, "errors": ["vdirsyncer unavailable"]}

    resolved = 0
    errors: list[str] = []
    mappings = pair.get("collections", [])
    owners = Counter(key for mapping in mappings for key in set(mapping[:3]) if key)
    async with aiohttp.TCPConnector(limit_per_host=4) as conn:
        for mapping in mappings:
            short = mapping[0]
            if collection and short != collection:
                continue
            try:
                links = _contact_links(cfg, pair_id, short)
            except Exception as exc:
                errors.append(f"{short}: {exc}")
                continue
            # Whole-pair legacy runs only have the logged short or side ID.
            keys = [key for key in dict.fromkeys(mapping[:3]) if owners[key] == 1]
            a_delta, b_delta = deltas.get(short, ({}, {}))
            # try a CalDAV side first, fall back to the other (incl. Google)
            sides = [(pair["a"], accs.get(pair["a"], {}), a_delta),
                     (pair["b"], accs.get(pair["b"], {}), b_delta)]
            sides.sort(key=lambda s: 0 if s[1].get("kind") != "google" else 1)
            pending = {link['google']['href'] for link in links.values()}
            links_only = False
            for acc_id, acc, delta in sides:
                conf = build_collection_config(acc_id, acc, svc, delta)
                if not conf:
                    continue
                try:
                    storage = await storage_instance_from_config(conf, create=False, connector=conn)
                    n = 0
                    kind = acc.get('kind')
                    async for href, _etag in storage.list():
                        if n >= MAX_ITEMS:
                            break
                        link = links.get((kind, href))
                        if links_only and not link:
                            continue
                        if link and link['google']['href'] not in pending:
                            continue
                        n += 1
                        try:
                            item, _ = await storage.get(href)
                            title, sub = parse_item(item.raw, cfg.get("display_timezone", "Europe/Berlin"))
                            uid = _logical_uid(links, kind, href, item)
                            if title and uid:
                                resolved += _backfill(db, pair_id, short, keys, uid, title, sub)
                                if link:
                                    pending.discard(link['google']['href'])
                                    if links_only and not pending:
                                        break
                        except Exception:
                            continue
                    if not pending:
                        break
                    # A successful DAV listing may omit cards or yield empty FN.
                    # Only a storage failure warrants a full second-side scan.
                    links_only = True
                except Exception as exc:
                    errors.append(f"{short}: {exc}")
                    continue
    return {"resolved": resolved, "errors": errors}
