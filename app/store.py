"""Configuration store: the web UI is the source of truth.

Model:
  accounts[<id>]  = { name, kind, ... }        # kind: icloud | google | caldav
  pairs[<id>]     = { name, service, a, b, conflict_resolution, collections }
  auth            = { username, pw_salt, pw_hash, secret }
  alerts          = { apprise_urls, on_failure, on_recovery, on_drift }
  counts          = { daily, hour }            # daily item-count check

A storage is generated per (account, service); its name is deterministic (see
storage_name) and is exactly what shows up in the vdirsyncer logs.
"""
from __future__ import annotations

import json
import os
import re
import threading
from copy import deepcopy
from typing import Any

# kind -> human-friendly default label (UI presets provide the rest)
KIND_LABEL = {"icloud": "iCloud", "google": "Google", "caldav": "CalDAV/CardDAV"}

# fields treated as secrets (never written to vdirsyncer.conf, only via env)
SECRET_FIELDS = {"password", "client_secret", "client_id"}

DEFAULT_CONFIG: dict[str, Any] = {
    "interval_seconds": 300,
    "sync_enabled": True,
    "base_url": "",  # optional public URL for OAuth redirects (e.g. https://cacs.example.com)
    "auth": {"username": "", "pw_salt": "", "pw_hash": "", "secret": ""},
    "accounts": {},
    "pairs": {},
    "alerts": {"apprise_urls": [], "on_failure": True, "on_recovery": True,
               "on_drift": True},
    "counts": {"daily": True, "hour": 3},
    # Housekeeping: how much history to keep so /data and /logs stay bounded.
    "housekeeping": {"log_max_mb": 8, "log_keep": 2, "keep_runs": 500,
                     "run_log_kb": 256},
}


def storage_name(account_id: str, service: str) -> str:
    """Deterministic vdirsyncer storage name for (account, service)."""
    suf = "cal" if service == "calendar" else "card"
    return f"acc_{account_id}_{suf}"


def vpair_name(pair_id: str, collection: str) -> str:
    """vdirsyncer pair name for a single CaCs mapping.

    Each mapping is synced as its own vdirsyncer pair so (a) per-mapping
    direction (read_only on a storage) doesn't have to be uniform across the
    pair, and (b) vdirsyncer's per-pair discovery cache key — which hashes the
    collections list + both storage configs incl. read_only — never collides
    between mappings of differing direction. Its status/cache live under this
    name, leaving the shared `<pid>.collections` register cache (used by
    clear/fix/enrich) untouched.
    """
    # vdirsyncer pair/storage names allow only [A-Za-z0-9_] (no hyphens etc.)
    safe = re.sub(r"[^A-Za-z0-9_]", "_", collection)
    return f"{pair_id}__{safe}"


def _deep_merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    out = deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


class ConfigStore:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._cfg = self._load()

    def _load(self) -> dict[str, Any]:
        cfg = deepcopy(DEFAULT_CONFIG)
        if os.path.exists(self.path):
            with open(self.path, encoding="utf-8") as f:
                cfg = _deep_merge(cfg, json.load(f))
        if os.environ.get("SYNC_INTERVAL"):
            try:
                cfg["interval_seconds"] = int(os.environ["SYNC_INTERVAL"])
            except ValueError:
                pass
        if not cfg["alerts"]["apprise_urls"] and os.environ.get("APPRISE_URLS"):
            cfg["alerts"]["apprise_urls"] = [
                u.strip() for u in os.environ["APPRISE_URLS"].split(",") if u.strip()
            ]
        return cfg

    def get(self) -> dict[str, Any]:
        with self._lock:
            return deepcopy(self._cfg)

    def save(self, new_cfg: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._cfg = _deep_merge(self._cfg, new_cfg)
            self._persist()
            return deepcopy(self._cfg)

    def replace(self, key: str, value: Any) -> None:
        """Replace a whole top-level key (e.g. accounts/pairs)."""
        with self._lock:
            self._cfg[key] = value
            self._persist()

    def _persist(self) -> None:
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self._cfg, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.path)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    # --- derived helpers ---------------------------------------------------
    def public_view(self) -> dict[str, Any]:
        """Config for the UI: secrets masked, auth/secret removed."""
        cfg = self.get()
        for acc in cfg["accounts"].values():
            for fld in list(acc):
                if fld in SECRET_FIELDS:
                    acc[fld] = "__SET__" if acc[fld] else ""
        cfg.pop("auth", None)
        return cfg

    def account(self, acc_id: str) -> dict[str, Any] | None:
        return self.get()["accounts"].get(acc_id)

    def pair_storages(self, pair: dict[str, Any]) -> tuple[str, str]:
        svc = pair.get("service", "calendar")
        return storage_name(pair["a"], svc), storage_name(pair["b"], svc)

    def resolve_dest(self, dest_storage: str, collection: str | None = None) -> dict[str, Any] | None:
        """From an activity's destination storage + collection, derive pair, the
        mapping short name and source/target account.

        vdirsyncer logs the *resolved* collection id (e.g. the iCloud calendar
        UUID), not our mapping short. We map it back to the short via the pair's
        collections so the status/cache lookups (keyed by short) and the stored
        display label line up.

        A storage is keyed by account+service, so several pairs can legitimately
        share one storage (e.g. every per-person calendar pair ends at the same
        CalDAV/CardDAV account). Prefer the pair that actually maps this
        collection, falling back to the first storage match only when no pair
        knows the collection.
        """
        cfg = self.get()
        accs = cfg["accounts"]
        fallback: dict[str, Any] | None = None
        for pid, p in cfg["pairs"].items():
            sa, sb = self.pair_storages(p)
            if dest_storage == sa:
                dst, src, side_idx = p["a"], p["b"], 1   # collection id at index 1
            elif dest_storage == sb:
                dst, src, side_idx = p["b"], p["a"], 2   # collection id at index 2
            else:
                continue
            labels = p.get("labels", {}) or {}
            short = None
            if collection is not None:
                for c in p.get("collections", []):
                    if len(c) > side_idx and c[side_idx] == collection:
                        short = c[0]
                        break
                if short is None and collection in labels:
                    short = collection           # already a short
            matched = short is not None
            short = short or collection
            info = {
                "pair": p.get("name") or pid,
                "pair_id": pid,
                "collection_short": short,
                "collection_label": labels.get(short) or short,
                "dst_name": accs.get(dst, {}).get("name", dst),
                "dst_kind": accs.get(dst, {}).get("kind", "caldav"),
                "src_name": accs.get(src, {}).get("name", src),
                "src_kind": accs.get(src, {}).get("kind", "caldav"),
            }
            if matched:
                return info
            if fallback is None:
                fallback = info
        return fallback
