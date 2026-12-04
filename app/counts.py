"""Count the items actually present on each side of every mapping.

Answers "how many contacts/events are on iCloud vs Google right now" so the UI
and the logs can show the real stock and surface drift between the two sides.
Read-only: it only lists hrefs (no item bodies are downloaded).
"""
from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import aiohttp

import enrich

log = logging.getLogger("cacs.counts")

MAX_ITEMS = 50000  # safety cap per collection

# last result + bookkeeping for the daily check (so the dashboard shows numbers
# without clicking, and a restart doesn't re-trigger today's run)
LAST_FILE = os.environ.get("CACS_COUNTS_FILE", "/data/counts.json")


async def _count_side(acc_id: str, acc: dict[str, Any], svc: str, delta: dict,
                      conn, storage_instance_from_config) -> tuple[int | None, str | None]:
    """(count, error). Lists hrefs only — no item downloads."""
    if acc.get("kind") == "google":
        suf = "cal" if svc == "calendar" else "card"
        if not os.path.exists(os.path.join(enrich.TOKEN_DIR, f"acc_{acc_id}_{suf}.token")):
            return None, "Google not connected"
        os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
    conf = enrich.build_collection_config(acc_id, acc, svc, delta)
    if not conf:
        return None, "no resolved collection — run 'Load collections'"
    try:
        storage = await storage_instance_from_config(conf, create=False, connector=conn)
        n = 0
        async for _href, _etag in storage.list():
            n += 1
            if n >= MAX_ITEMS:
                break
        return n, None
    except Exception as exc:
        return None, str(exc)[:160]


async def count_pairs(store, pair_id: str | None = None) -> dict[str, Any]:
    cfg = store.get()
    pairs = cfg["pairs"]
    if pair_id:
        if pair_id not in pairs:
            return {"error": "unknown pair", "rows": [], "totals": []}
        pairs = {pair_id: pairs[pair_id]}
    accs = cfg["accounts"]

    try:
        from vdirsyncer.cli.utils import storage_instance_from_config
    except Exception:
        return {"error": "vdirsyncer API unavailable", "rows": [], "totals": []}

    rows: list[dict[str, Any]] = []
    totals: dict[tuple[str, str], int] = {}

    async with aiohttp.TCPConnector(limit_per_host=4) as conn:
        for pid, p in pairs.items():
            svc = p.get("service", "calendar")
            labels = p.get("labels", {}) or {}
            deltas = enrich._collection_deltas(pid)
            for mapping in p.get("collections", []):
                if not mapping:
                    continue
                short = mapping[0]
                row: dict[str, Any] = {
                    "pair": p.get("name") or pid, "pair_id": pid, "service": svc,
                    "mapping": short, "label": labels.get(short) or short,
                    # per-mapping direction, so the UI can show which way items flow
                    "direction": (mapping[3] if len(mapping) > 3 else None)
                                 or p.get("direction") or "both",
                }
                for side in ("a", "b"):
                    acc_id = p.get(side)
                    acc = accs.get(acc_id, {})
                    delta = deltas.get(short, ({}, {}))[0 if side == "a" else 1]
                    n, err = await _count_side(acc_id, acc, svc, delta, conn,
                                               storage_instance_from_config)
                    name = acc.get("name", acc_id)
                    row[side] = {"account": name, "kind": acc.get("kind", "caldav"),
                                 "count": n, "error": err}
                    if n is not None:
                        totals[(name, svc)] = totals.get((name, svc), 0) + n
                a, b = row["a"]["count"], row["b"]["count"]
                row["match"] = (a == b) if (a is not None and b is not None) else None
                row["diff"] = (a - b) if (a is not None and b is not None) else None
                rows.append(row)

    return {
        "rows": rows,
        "totals": [{"account": acc, "service": svc, "count": n}
                   for (acc, svc), n in sorted(totals.items())],
    }


def summary_text(res: dict[str, Any]) -> str:
    """Human-readable block for the run log / container log."""
    if res.get("error"):
        return f"counts failed: {res['error']}"
    lines = []
    for r in res.get("rows", []):
        def side(s):
            d = r[s]
            return f"{d['account']}={d['count'] if d['count'] is not None else '?' + (' (' + d['error'] + ')' if d['error'] else '')}"
        mark = "OK" if r.get("match") else ("DIFF %+d" % r["diff"] if r.get("diff") not in (None, 0) else "?")
        lines.append(f"[{r['service']}] {r['pair']} / {r['label']}: {side('a')} vs {side('b')} -> {mark}")
    for t in res.get("totals", []):
        lines.append(f"TOTAL {t['account']} ({t['service']}): {t['count']}")
    return "\n".join(lines) or "no mappings"


# --- persistence / drift ---------------------------------------------------

def save_last(res: dict[str, Any], *, trigger: str = "manual",
              extra: dict[str, Any] | None = None) -> None:
    """Remember the latest result so the dashboard can show it right away."""
    prev = load_last()
    data = {k: res.get(k) for k in ("rows", "totals", "error")}
    data["checked_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    data["trigger"] = trigger
    # keep bookkeeping fields across writes unless explicitly replaced
    for k in ("last_daily", "drift_notified"):
        if k in prev:
            data[k] = prev[k]
    if extra:
        data.update(extra)
    try:
        os.makedirs(os.path.dirname(LAST_FILE), exist_ok=True)
        tmp = LAST_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, LAST_FILE)
    except Exception as exc:  # pragma: no cover
        log.warning("could not store counts: %s", exc)


def load_last() -> dict[str, Any]:
    try:
        with open(LAST_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def mark_daily(day: str) -> None:
    """Record that the daily check ran for `day` (YYYY-MM-DD)."""
    data = load_last()
    data["last_daily"] = day
    try:
        os.makedirs(os.path.dirname(LAST_FILE), exist_ok=True)
        with open(LAST_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception as exc:  # pragma: no cover
        log.warning("could not store counts: %s", exc)


def drift_rows(res: dict[str, Any]) -> list[dict[str, Any]]:
    """Mappings whose two sides hold a different number of items."""
    return [r for r in res.get("rows", []) if r.get("match") is False]


def error_rows(res: dict[str, Any]) -> list[dict[str, Any]]:
    """Mappings where at least one side could not be counted."""
    return [r for r in res.get("rows", [])
            if r["a"].get("error") or r["b"].get("error")]


def drift_signature(res: dict[str, Any]) -> str:
    """Stable fingerprint of the current drift, to avoid identical repeats."""
    return "|".join(f"{r['pair_id']}/{r['mapping']}={r['diff']}"
                    for r in drift_rows(res))


def drift_body(res: dict[str, Any]) -> str:
    """Notification text: the drifting mappings first, then the totals."""
    lines = []
    for r in drift_rows(res):
        lines.append(f"[{r['service']}] {r['pair']} / {r['label']}: "
                     f"{r['a']['account']}={r['a']['count']} vs "
                     f"{r['b']['account']}={r['b']['count']} "
                     f"({r['diff']:+d})")
    errs = error_rows(res)
    if errs:
        lines.append("")
        lines.append("Not countable:")
        for r in errs:
            for s in ("a", "b"):
                if r[s].get("error"):
                    lines.append(f"[{r['service']}] {r['pair']} / {r['label']}: "
                                 f"{r[s]['account']}: {r[s]['error']}")
    if res.get("totals"):
        lines.append("")
        lines.append("Totals:")
        for t in res["totals"]:
            lines.append(f"{t['account']} ({t['service']}): {t['count']}")
    return "\n".join(lines)
