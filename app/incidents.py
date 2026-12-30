"""Open sync incidents keyed by pair ID and mapping short name."""
import re
import sqlite3
import time
from contextlib import closing

import alerts


def init(db_path):
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS sync_incidents (
            pair TEXT NOT NULL, collection TEXT NOT NULL,
            started REAL NOT NULL, last_alert REAL, reason TEXT NOT NULL,
            failures INTEGER NOT NULL, last_run INTEGER NOT NULL,
            PRIMARY KEY (pair, collection)
        )""")


def record(db_path, cfg, pair, collection, run_id, status, reason, *, now=None):
    if status not in ("success", "success_retry", "failed") or not pair or not collection:
        return
    now = time.time() if now is None else now
    settings = cfg.get("alerts", {})
    urls = settings.get("apprise_urls")
    if status != "failed":
        with closing(sqlite3.connect(db_path)) as db, db:
            db.row_factory = sqlite3.Row
            row = db.execute("""DELETE FROM sync_incidents
                                WHERE pair=? AND collection=? AND last_run<? RETURNING *""",
                             (pair, collection, run_id)).fetchone()
        if row and urls and settings.get("on_recovery", True):
            hours, seconds = divmod(max(0, int(now - row["started"])), 3600)
            body = _body(cfg, pair, collection, run_id, row["reason"])
            body += f"\nDuration: {hours}h {seconds // 60}m {seconds % 60}s · Failed runs: {row['failures']}"
            alerts.notify(urls, "✅ CaCs: sync recovered", body, kind="success")
        return
    reason = reason or "Unknown sync error"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT * FROM sync_incidents WHERE pair=? AND collection=?",
                         (pair, collection)).fetchone()
        if old and old["last_run"] >= run_id:
            return
        changed = not old or _cause(reason) != _cause(old["reason"])
        send = changed and urls and settings.get("on_failure", True)
        last_alert = now if send else (old["last_alert"] if old else None)
        db.execute("""INSERT INTO sync_incidents
                      (pair, collection, started, last_alert, reason, failures, last_run)
                      VALUES (?,?,?,?,?,1,?)
                      ON CONFLICT(pair, collection) DO UPDATE SET
                      failures=failures+1, reason=excluded.reason,
                      last_run=excluded.last_run, last_alert=excluded.last_alert""",
                   (pair, collection, now, last_alert, reason, run_id))
    if send:
        body = _body(cfg, pair, collection, run_id, reason)
        alerts.notify(urls, "❌ CaCs: sync failed", body, kind="failure")


def _cause(reason):
    # Keep meaningful numbers such as HTTP status codes.
    text = re.sub(r"\b(?:run|lauf)(?:[_ -]?id)?\s*[:=#]?\s*\d+\b", "", reason, flags=re.I)
    text = re.sub(r"\b(?:\d{4}-\d{2}-\d{2}[T ])?\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?", "", text)
    return " ".join(text.split())


def _body(cfg, pair, collection, run_id, reason):
    p = cfg.get("pairs", {}).get(pair, {})
    accounts = cfg.get("accounts", {})
    names = [accounts.get(p.get(side), {}).get("name") or p.get(side) or "?"
             for side in ("a", "b")]
    label = (p.get("labels") or {}).get(collection) or collection
    return f"{label} ({names[0]} ↔ {names[1]}) · Run #{run_id}\n{reason}"


def remind(db_path, cfg, *, now=None):
    now = time.time() if now is None else now
    settings = cfg.get("alerts", {})
    if not settings.get("apprise_urls") or not settings.get("on_failure", True):
        return
    hours = settings.get("reminder_hours", 6)
    if not isinstance(hours, int) or hours < 1:
        hours = 6
    cutoff = now - hours * 3600
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        due = db.execute("""SELECT pair, collection FROM sync_incidents
                            WHERE last_alert IS NULL OR last_alert<=?""", (cutoff,)).fetchall()
        for pair, collection in due:
            if "pairs" in cfg:
                p = cfg["pairs"].get(pair)
                if p is None or ("collections" in p and not any(
                        c and c[0] == collection for c in p["collections"])):
                    continue
            # Recheck after potentially slow delivery for another mapping.
            # Commit each claim before network I/O; never hold a write lock there.
            with db:
                row = db.execute("""UPDATE sync_incidents SET last_alert=?
                                    WHERE pair=? AND collection=?
                                    AND (last_alert IS NULL OR last_alert<=?) RETURNING *""",
                                 (now, pair, collection, cutoff)).fetchone()
            if row:
                body = _body(cfg, pair, collection, row["last_run"], row["reason"])
                alerts.notify(settings["apprise_urls"], "❌ CaCs: sync still failing", body, kind="failure")
