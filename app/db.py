"""SQLite store for sync runs and activities."""
from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    kind         TEXT NOT NULL,            -- sync | discover | clear
    pair         TEXT,                     -- pair name/id or NULL (=all)
    collection   TEXT,                     -- mapping short name or NULL (=whole pair)
    trigger      TEXT NOT NULL,            -- scheduled | manual
    status       TEXT NOT NULL,            -- running | success | failed
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    rc           INTEGER,
    n_create     INTEGER DEFAULT 0,
    n_update     INTEGER DEFAULT 0,
    n_delete     INTEGER DEFAULT 0,
    n_errors     INTEGER DEFAULT 0,
    log          TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS activities (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    ts          TEXT NOT NULL,
    action      TEXT NOT NULL,             -- create | update | delete
    ident       TEXT NOT NULL,
    pair        TEXT,
    collection  TEXT,                       -- mapping short name
    collection_label TEXT,                  -- real calendar/address-book display name
    title       TEXT,                       -- event/contact title (best-effort)
    subtitle    TEXT,                       -- date / extra detail (best-effort)
    src_name    TEXT,                       -- source account (name)
    src_kind    TEXT,                       -- icloud | google | caldav
    dst_name    TEXT,                       -- target account (name)
    dst_kind    TEXT
);

-- Mappings whose credentials the server rejected. Retrying a 401 on every
-- interval gets the account throttled, so a rejected mapping is held back
-- until retry_at (NULL = parked: only a manual run or a fix releases it).
CREATE TABLE IF NOT EXISTS auth_blocks (
    vpair       TEXT PRIMARY KEY,         -- pair+collection, as vdirsyncer names it
    pair        TEXT,
    collection  TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    reason      TEXT,
    first_at    TEXT,
    last_at     TEXT,
    retry_at    REAL                      -- unix seconds; NULL = parked
);

CREATE INDEX IF NOT EXISTS idx_act_run ON activities(run_id);
CREATE INDEX IF NOT EXISTS idx_act_ts  ON activities(ts);
CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_at);
"""


class Database:
    def __init__(self, path: str):
        self.path = path
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Add columns introduced after the first release to existing DBs."""
        acols = {r["name"] for r in self._conn.execute("PRAGMA table_info(activities)")}
        for col in ("collection_label", "title", "subtitle"):
            if col not in acols:
                self._conn.execute(f"ALTER TABLE activities ADD COLUMN {col} TEXT")
        rcols = {r["name"] for r in self._conn.execute("PRAGMA table_info(runs)")}
        if "collection" not in rcols:
            self._conn.execute("ALTER TABLE runs ADD COLUMN collection TEXT")

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._conn.cursor()
            try:
                yield cur
                self._conn.commit()
            finally:
                cur.close()

    # --- Runs --------------------------------------------------------------
    def close_interrupted_runs(self, now: str) -> None:
        """Single runner startup: never resume remote writes implicitly."""
        with self._cursor() as cur:
            cur.execute("UPDATE runs SET status='incomplete', finished_at=?, rc=-1, "
                        "log=log || ? WHERE status='running' AND kind IN ('repair','sync','clear')",
                        (now, "Interrupted before completion. Check remote state before retrying."))

    def start_run(self, kind: str, pair: str | None, trigger: str, started_at: str,
                  collection: str | None = None) -> int:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO runs (kind, pair, collection, trigger, status, started_at) "
                "VALUES (?,?,?,?,?,?)",
                (kind, pair, collection, trigger, "running", started_at),
            )
            return int(cur.lastrowid)

    def finish_run(
        self, run_id: int, *, status: str, finished_at: str, rc: int,
        n_create: int, n_update: int, n_delete: int, n_errors: int, log: str,
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE runs SET status=?, finished_at=?, rc=?, n_create=?, "
                "n_update=?, n_delete=?, n_errors=?, log=? WHERE id=?",
                (status, finished_at, rc, n_create, n_update, n_delete, n_errors, log, run_id),
            )

    def add_activity(self, run_id: int, ts: str, act: dict[str, Any]) -> int:
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO activities (run_id, ts, action, ident, pair, collection, "
                "collection_label, title, subtitle, src_name, src_kind, dst_name, dst_kind) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run_id, ts, act["action"], act["ident"], act.get("pair"),
                    act.get("collection"), act.get("collection_label"),
                    act.get("title"), act.get("subtitle"),
                    act.get("src_name"), act.get("src_kind"),
                    act.get("dst_name"), act.get("dst_kind"),
                ),
            )
            return int(cur.lastrowid)

    def set_activity_detail(self, activity_id: int, title: str | None,
                            subtitle: str | None) -> None:
        with self._cursor() as cur:
            cur.execute("UPDATE activities SET title=?, subtitle=? WHERE id=?",
                        (title, subtitle, activity_id))

    def set_titles_by_uid(self, collection: str, uid: str, title: str | None,
                          subtitle: str | None) -> int:
        """Backfill title/subtitle for activity rows matching (collection, uid)
        that don't have a title yet. Returns rows updated."""
        with self._cursor() as cur:
            cur.execute(
                "UPDATE activities SET title=?, subtitle=? "
                "WHERE collection=? AND ident=? AND (title IS NULL OR title='')",
                (title, subtitle, collection, uid))
            return cur.rowcount

    def list_runs(self, limit: int = 50, offset: int = 0, kind: str | None = None) -> list[sqlite3.Row]:
        q = "SELECT * FROM runs"
        params: list[Any] = []
        if kind:
            q += " WHERE kind=?"
            params.append(kind)
        q += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params += [limit, offset]
        with self._cursor() as cur:
            cur.execute(q, params)
            return cur.fetchall()

    def get_run(self, run_id: int) -> sqlite3.Row | None:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM runs WHERE id=?", (run_id,))
            return cur.fetchone()

    def contact_creations(self, pair, collection):
        """Recent, titled uploads from this mapping only; no new DB schema."""
        with self._cursor() as cur:
            return cur.execute(
                "SELECT a.dst_kind, a.ident, a.title FROM activities a JOIN runs r ON r.id=a.run_id "
                "WHERE r.kind='sync' AND r.pair=? AND r.collection=? AND r.status='success' "
                "AND a.action='create' AND a.title IS NOT NULL AND a.title!='' "
                "AND julianday(r.started_at) >= julianday('now','-1 day') "
                "ORDER BY a.id DESC LIMIT 1000", (pair, collection)).fetchall()

    def run_activities(self, run_id: int) -> list[sqlite3.Row]:
        with self._cursor() as cur:
            cur.execute("SELECT * FROM activities WHERE run_id=? ORDER BY id", (run_id,))
            return cur.fetchall()

    def recent_activities(self, limit: int = 100, action: str | None = None,
                          pair: str | None = None, since: str | None = None) -> list[sqlite3.Row]:
        q = "SELECT * FROM activities"
        where, params = [], []
        if action:
            where.append("action=?"); params.append(action)
        if pair:
            where.append("pair=?"); params.append(pair)
        if since:
            where.append("ts>=?"); params.append(since)
        if where:
            q += " WHERE " + " AND ".join(where)
        q += " ORDER BY id DESC LIMIT ?"
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(q, params)
            return cur.fetchall()

    def clear_activities(self, since: str | None = None) -> int:
        """Delete activity rows (all, or only those older than `since`)."""
        with self._cursor() as cur:
            if since:
                cur.execute("DELETE FROM activities WHERE ts < ?", (since,))
            else:
                cur.execute("DELETE FROM activities")
            return cur.rowcount

    def last_run(self, kind: str = "sync") -> sqlite3.Row | None:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM runs WHERE kind=? AND status!='running' "
                "ORDER BY id DESC LIMIT 1", (kind,))
            return cur.fetchone()

    def stats(self) -> dict[str, int]:
        with self._cursor() as cur:
            cur.execute("SELECT COALESCE(SUM(n_create),0) c, COALESCE(SUM(n_update),0) u, "
                        "COALESCE(SUM(n_delete),0) d FROM runs WHERE kind='sync'")
            r = cur.fetchone()
            return {"create": r["c"], "update": r["u"], "delete": r["d"]}

    def reset_stats(self) -> int:
        """Zero the create/update/delete counters the dashboard totals are summed
        from (sync runs). Run history/status/logs are kept; only the counts reset.
        Returns the number of runs affected."""
        with self._cursor() as cur:
            cur.execute("UPDATE runs SET n_create=0, n_update=0, n_delete=0 WHERE kind='sync'")
            return cur.rowcount

    def prune_runs(self, keep: int = 500) -> None:
        """Delete runs older than the newest `keep` (activities via cascade)."""
        keep = max(10, int(keep or 500))
        with self._cursor() as cur:
            cur.execute(
                "DELETE FROM runs WHERE id NOT IN "
                "(SELECT id FROM runs ORDER BY id DESC LIMIT ?)", (keep,))

    def count_runs(self) -> int:
        with self._cursor() as cur:
            return int(cur.execute("SELECT COUNT(*) FROM runs").fetchone()[0])

    # --- rejected credentials ------------------------------------------------
    def auth_block(self, vpair: str) -> dict[str, Any] | None:
        with self._cursor() as cur:
            row = cur.execute(
                "SELECT * FROM auth_blocks WHERE vpair=?", (vpair,)).fetchone()
        return dict(row) if row else None

    def auth_blocks(self) -> list[dict[str, Any]]:
        with self._cursor() as cur:
            return [dict(r) for r in cur.execute(
                "SELECT * FROM auth_blocks ORDER BY first_at")]

    def note_auth_failure(self, vpair: str, pair: str | None, collection: str | None,
                          reason: str, now_iso: str, retry_at: float | None) -> int:
        """Record one rejected sign-in and return the new consecutive-failure count.

        first_at is kept across failures so the UI can say how long a mapping has
        been locked out, not just when it last tried.
        """
        with self._cursor() as cur:
            cur.execute(
                "INSERT INTO auth_blocks "
                "  (vpair, pair, collection, attempts, reason, first_at, last_at, retry_at) "
                "VALUES (?,?,?,1,?,?,?,?) "
                "ON CONFLICT(vpair) DO UPDATE SET "
                "  attempts = auth_blocks.attempts + 1, reason = excluded.reason, "
                "  last_at = excluded.last_at, retry_at = excluded.retry_at",
                (vpair, pair, collection, reason, now_iso, now_iso, retry_at))
            return int(cur.execute(
                "SELECT attempts FROM auth_blocks WHERE vpair=?", (vpair,)).fetchone()[0])

    def set_auth_retry(self, vpair: str, retry_at: float | None) -> None:
        with self._cursor() as cur:
            cur.execute("UPDATE auth_blocks SET retry_at=? WHERE vpair=?",
                        (retry_at, vpair))

    def clear_auth_block(self, vpair: str) -> bool:
        with self._cursor() as cur:
            cur.execute("DELETE FROM auth_blocks WHERE vpair=?", (vpair,))
            return cur.rowcount > 0

    def clear_auth_blocks(self) -> int:
        with self._cursor() as cur:
            cur.execute("DELETE FROM auth_blocks")
            return cur.rowcount

    # --- file size -----------------------------------------------------------
    def size(self) -> dict[str, int]:
        """What the database costs on disk, and how much of that is recoverable.

        `bytes` counts the WAL alongside the main file, because that is what the
        volume actually holds. `free` is the space a VACUUM would hand back:
        SQLite keeps the pages a DELETE frees inside the file and reuses them, so
        a database pruned on every run still grows to its high-water mark and
        stays there."""
        with self._cursor() as cur:
            page = cur.execute("PRAGMA page_size").fetchone()[0]
            total = cur.execute("PRAGMA page_count").fetchone()[0]
            freed = cur.execute("PRAGMA freelist_count").fetchone()[0]
        disk = 0
        for suffix in ("", "-wal"):
            try:
                disk += os.path.getsize(self.path + suffix)
            except OSError:
                pass
        return {"bytes": disk, "free": freed * page, "live": (total - freed) * page}

    def vacuum(self, min_free_ratio: float = 0.25) -> int:
        """Hand unused space back to the filesystem. Returns the bytes freed.

        Two things hold space: pages freed by DELETE, which only a VACUUM
        returns, and the write-ahead log, which only a checkpoint truncates. A
        VACUUM in WAL mode writes the compacted database into the WAL, so
        without the checkpoint afterwards the file on disk does not shrink at
        all — it grows. Both steps, in that order."""
        before = self.size()["bytes"]
        with self._lock:
            self._conn.commit()
            # Cheap, and the WAL can outgrow the database on its own.
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            page = self._conn.execute("PRAGMA page_size").fetchone()[0]
            total = self._conn.execute("PRAGMA page_count").fetchone()[0]
            freed = self._conn.execute("PRAGMA freelist_count").fetchone()[0]
            if total and freed / total >= min_free_ratio:
                # VACUUM cannot run inside a transaction.
                self._conn.commit()
                self._conn.execute("VACUUM")
                self._conn.commit()
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return max(0, before - self.size()["bytes"])