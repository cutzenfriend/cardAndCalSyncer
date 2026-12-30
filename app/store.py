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
    "display_timezone": "Europe/Berlin",
    "base_url": "",  # optional public URL for OAuth redirects (e.g. https://cacs.example.com)
    "auth": {"username": "", "pw_salt": "", "pw_hash": "", "secret": ""},
    "accounts": {},
    "pairs": {},
    "alerts": {"apprise_urls": [], "on_failure": True, "on_recovery": True,
               "on_drift": True, "reminder_hours": 6},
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

    @staticmethod
    def pair_storages(pair: dict[str, Any]) -> tuple[str, str]:
        svc = pair.get("service", "calendar")
        return storage_name(pair["a"], svc), storage_name(pair["b"], svc)

    def resolve_dest(self, dest_storage: str, collection: str | None = None) -> dict[str, Any] | None:
        """Resolve logs without run context. A storage identifies account +
        service, not a pair. Rank destination IDs above shorts across *all*
        pairs and only fall back to storage alone when it is unambiguous.
        """
        cfg = self.get()
        exact, aliases, fallback = [], [], []
        for pid, p in cfg["pairs"].items():
            sa, sb = self.pair_storages(p)
            if dest_storage == sa:
                side_idx = 1
            elif dest_storage == sb:
                side_idx = 2
            else:
                continue
            fallback.append((pid, side_idx, collection))
            if not collection:
                continue
            mappings = p.get("collections", [])
            labels = p.get("labels") or {}
            for c in mappings:
                if len(c) > side_idx and c[side_idx] == collection:
                    exact.append((pid, side_idx, c[0]))
            shorts = {short for short, label in labels.items() if label == collection}
            if collection in labels or any(c and c[0] == collection for c in mappings):
                shorts.add(collection)
            aliases.extend((pid, side_idx, short) for short in shorts)

        matches = exact or aliases or fallback
        if len(matches) != 1:
            return None
        return self._activity_info(cfg, *matches[0])

    @classmethod
    def activity_destinations(cls, cfg: dict[str, Any], pid: str,
                              short: str) -> dict[str, dict[str, Any]]:
        """Use the exact sync config snapshot; only direction comes from the log."""
        return {storage: cls._activity_info(cfg, pid, side, short)
                for side, storage in enumerate(cls.pair_storages(cfg["pairs"][pid]), 1)}

    @staticmethod
    def _activity_info(cfg, pid, side_idx, short) -> dict[str, Any]:
        accs = cfg["accounts"]
        p = cfg["pairs"][pid]
        dst, src = (p["a"], p["b"]) if side_idx == 1 else (p["b"], p["a"])
        labels = p.get("labels") or {}
        return {
            "pair": p.get("name") or pid,
            "pair_id": pid,
            "collection_short": short,
            "collection_label": labels.get(short) or short,
            "dst_name": accs.get(dst, {}).get("name", dst),
            "dst_kind": accs.get(dst, {}).get("kind", "caldav"),
            "src_name": accs.get(src, {}).get("name", src),
            "src_kind": accs.get(src, {}).get("kind", "caldav"),
        }
