"""Count the items actually present on each side of every mapping.

Answers "how many contacts/events are on iCloud vs Google right now" so the UI
and the logs can show the real stock and surface drift between the two sides.
Read-only: it only lists hrefs (no item bodies are downloaded).
"""
from __future__ import annotations

import logging
import os
from typing import Any

import aiohttp

import enrich

log = logging.getLogger("cacs.counts")

MAX_ITEMS = 50000  # safety cap per collection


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
