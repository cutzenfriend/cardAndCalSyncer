"""Runs vdirsyncer (sync/discover), parses the output, and persists results."""
from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
from datetime import datetime, timezone
from typing import Any

import alerts
import clear as clear_mod
import clear_journal
import confgen
import contact_guard
import counts as counts_mod
import diagnose as diag_mod
import enrich
import fixuids
import incidents
from mapping_safety import linked_mappings
import sync_attempts
import repair_journal
import parser
from db import Database
from store import ConfigStore, vpair_name

log = logging.getLogger("cacs.runner")

CONFIG_FILE = "/config/vdirsyncer.conf"
DISCOVER_CONF = "/config/.discover.conf"
# /logs is the container's bind mount; CACS_LOG moves it for other layouts.
ROLLING_LOG = os.environ.get("CACS_LOG", "/logs/vdirsyncer.log")
LINE_CAP = 16384  # max chars kept per output line (truncate huge base64 dumps)

# Housekeeping defaults, overridden per install from config["housekeeping"].
HK_DEFAULTS = {"log_max_mb": 8, "log_keep": 2, "keep_runs": 500, "run_log_kb": 256}

# How long a mapping waits after its credentials were rejected, per consecutive
# failure. A 401 is not a transient network error: the password is wrong until
# someone changes it, and knocking every few minutes gets the account throttled
# — iCloud stops accepting even a corrected password for a while. After the
# ladder runs out the mapping is parked until a manual run or a fix releases it.
AUTH_BACKOFF = (900, 3600, 21600)          # 15 min, 1 h, 6 h

_AUTH_RE = re.compile(
    r"\b(?:401|403)\b[^\n]*?\b(?:unauthorized|forbidden)\b"
    r"|\b(?:unauthorized|forbidden)\b[^\n]*?\b(?:401|403)\b", re.I)


def auth_retry_delay(attempts: int) -> int | None:
    """Seconds to wait before the next scheduled attempt, or None once parked."""
    if attempts <= 0:
        return AUTH_BACKOFF[0]
    if attempts <= len(AUTH_BACKOFF):
        return AUTH_BACKOFF[attempts - 1]
    return None


def _human_delay(seconds: int) -> str:
    """A delay as a person would say it: "15 min", "1 h", "6 h"."""
    if seconds < 3600:
        return f"{round(seconds / 60)} min"
    hours = seconds / 3600
    return f"{hours:.0f} h" if hours == int(hours) else f"{hours:.1f} h"


def auth_failure(lines: list[str]) -> str | None:
    """The first line that shows the server rejected our credentials, if any.

    Matched on the rendered output rather than an exception type because the
    cause reaches us as vdirsyncer's text; it reports a 401 as a generic
    "Unknown error occurred for <pair>: 401, message='Unauthorized'".
    """
    for line in lines:
        if _AUTH_RE.search(line):
            return line.strip()[:400]
    return None


def _bounded(value: Any, lo: int, hi: int, fallback: int) -> int:
    """An int inside [lo, hi]. Anything unusable falls back — cacs.json can be
    hand-edited, and this runs on every sync."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(lo, min(hi, n))


def housekeeping(cfg: dict) -> dict:
    """The housekeeping settings, clamped to values that cannot break the app."""
    hk = dict(HK_DEFAULTS)
    got = cfg.get("housekeeping")
    if isinstance(got, dict):
        hk.update(got)
    return {
        "log_max_mb": _bounded(hk.get("log_max_mb"), 1, 512, 8),
        "log_keep": _bounded(hk.get("log_keep"), 0, 10, 2),
        "keep_runs": _bounded(hk.get("keep_runs"), 10, 100000, 500),
        "run_log_kb": _bounded(hk.get("run_log_kb"), 16, 8192, 256),
    }


def rotate_log(path: str, max_mb: int, keep: int) -> bool:
    """Start a fresh log file once the current one passes max_mb.

    Called before a run opens the file, so no writer holds it. `keep` older
    generations are kept as <path>.1 … <path>.<keep>; the oldest is dropped.
    Returns True when a rotation happened."""
    try:
        if os.path.getsize(path) < max_mb * 1024 * 1024:
            return False
    except OSError:
        return False
    try:
        if keep <= 0:
            os.remove(path)
            return True
        for i in range(keep, 0, -1):
            src = path if i == 1 else f"{path}.{i - 1}"
            dst = f"{path}.{i}"
            if os.path.exists(src):
                os.replace(src, dst)
        return True
    except OSError:
        log.exception("Could not rotate %s", path)
        return False


def join_log(lines: list[str], kb: int) -> str:
    """One run's output for the database, capped at kb kilobytes.

    Keeps the tail: when vdirsyncer fails it says why on its way out, and a
    verbose diagnose run can otherwise store megabytes per run."""
    text = "\n".join(lines)
    cap = kb * 1024
    if len(text) <= cap:
        return text
    cut = text[-cap:]
    dropped = len(text) - len(cut)
    return f"[CaCs] {dropped} earlier characters omitted — see the full log\n…{cut}"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


_HTTP_REASON = re.compile(r"^\s*(\d{3})\b,?\s*(?:message=['\"]([^'\"]*)['\"])?")


def _short_reason(reason: str) -> str:
    """Trim a verbose vdirsyncer/aiohttp reason for the UI, e.g.
    "400, message='Bad Request', url='…'" -> "400 Bad Request"."""
    m = _HTTP_REASON.match(reason or "")
    if m:
        return (m.group(1) + (" " + m.group(2) if m.group(2) else "")).strip()
    return (reason or "").strip()[:80]


def _first_failure_block(lines: list[str]) -> tuple[str, str]:
    """From a DEBUG sync, pull the first item PUT through its error — that block
    holds the request (incl. the item body) and the server's response body (which
    vdirsyncer logs at DEBUG for status >= 400). Returns (block, short_reason)."""
    start = None
    for i, l in enumerate(lines):
        if " PUT " in f" {l}" and (".vcf" in l or ".ics" in l):
            start = i
            break
    if start is None:
        return "", ""
    block: list[str] = []
    reason = ""
    for l in lines[start:start + 60]:
        block.append(l)
        m = re.search(r"Unknown error occurred for \S+:\s*(.+)$", l)
        if m:
            reason = _short_reason(m.group(1))
            break
    return "\n".join(block), reason


class Runner:
    def __init__(self, db: Database, store: ConfigStore):
        clear_journal.init(db.path)
        incidents.init(db.path)
        repair_journal.init(db.path)
        db.close_interrupted_runs(_now())
        self.db = db
        self.store = store
        from dup_api import Maintenance
        self._lock = asyncio.Lock()
        self.duplicates = Maintenance(self)
        self.busy = False
        self.busy_since: float | None = None
        self.busy_what: str | None = None
        self.busy_pair: str | None = None
        self._op_task: asyncio.Task | None = None

    def _run_log(self, lines: list[str]) -> str:
        """The run's output as stored in the database, capped per config."""
        return join_log(lines, housekeeping(self.store.get())["run_log_kb"])

    def prune(self) -> None:
        """Drop run history past the configured cap."""
        self.db.prune_runs(housekeeping(self.store.get())["keep_runs"])

    # --- rejected credentials ----------------------------------------------
    def blocked_until(self, vpair: str) -> float | None:
        """When this mapping may be tried again on a schedule, if it is held back.

        Returns the unix time to wait for, `math.inf` when parked indefinitely,
        and None when the mapping is free to run.
        """
        b = self.db.auth_block(vpair)
        if not b:
            return None
        if b["retry_at"] is None:
            return math.inf
        return float(b["retry_at"]) if time.time() < b["retry_at"] else None

    def _note_auth(self, vpair: str, pair: str | None, collection: str | None,
                   status: str, rejected: str | None) -> str:
        """Open, extend or lift this mapping's credential block after a run.

        Returns a note for the run log, so the reason for a long pause is
        visible where someone looking at a failed run will actually find it.
        """
        if status in ("success", "success_retry") or not rejected:
            # Any run that gets through means the credentials work again. A
            # failure for some other reason is not evidence either way, so the
            # block is only lifted on an actual success.
            if status in ("success", "success_retry") and self.db.clear_auth_block(vpair):
                log.info("%s: credentials accepted again — resuming the schedule", vpair)
            return ""
        delay = None
        try:
            attempts = self.db.note_auth_failure(
                vpair, pair, collection, rejected, _now(), None)
            delay = auth_retry_delay(attempts)
            self.db.set_auth_retry(vpair, None if delay is None else time.time() + delay)
        except Exception:
            log.exception("%s: could not record the rejected sign-in", vpair)
            return ""
        if delay is None:
            log.warning("%s: credentials rejected %dx — parked until the next "
                        "manual run", vpair, attempts)
            return ("[CaCs] The server rejected these credentials "
                    f"{attempts} times in a row. This mapping is now parked and "
                    "will NOT be retried on the schedule — repeated failed "
                    "sign-ins get the account throttled, and iCloud then refuses "
                    "even a corrected password for a while. Fix the account "
                    "password, then start a sync by hand to release it.\n\n")
        log.warning("%s: credentials rejected (%dx) — next scheduled attempt in %s",
                    vpair, attempts, _human_delay(delay))
        return (f"[CaCs] The server rejected these credentials. Holding this "
                f"mapping back for {_human_delay(delay)} instead of retrying "
                f"every interval, because repeated failed sign-ins get the "
                f"account throttled. A manual sync tries again right away.\n\n")

    # --- subprocess --------------------------------------------------------
    async def _exec(self, cmd: list[str], secret_env: dict[str, str],
                    run_id: int, idle_timeout: int = 300) -> tuple[int, list[str]]:
        env = dict(os.environ)
        env.update(secret_env)
        env.setdefault("HOME", "/data")
        # Google returns the full granted scope on refresh while vdirsyncer's
        # per-storage session requests a single scope; relax oauthlib's scope
        # check so the refresh doesn't raise "Scope has changed".
        env["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
        lines: list[str] = []
        os.makedirs(os.path.dirname(ROLLING_LOG), exist_ok=True)
        hk = housekeeping(self.store.get())
        rotate_log(ROLLING_LOG, hk["log_max_mb"], hk["log_keep"])
        with open(ROLLING_LOG, "a", encoding="utf-8") as rl:
            rl.write(f"\n===== run #{run_id} :: {sync_attempts.sanitize(' '.join(cmd[3:]), secret_env)} :: {_now()} =====\n")
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
            )

            def _emit(raw: bytes) -> None:
                text = raw.decode("utf-8", "replace").rstrip("\r\n")
                line = sync_attempts.sanitize(text, secret_env)
                if len(line) > LINE_CAP:
                    line = line[:LINE_CAP] + " …[truncated]"
                lines.append(line)
                rl.write(f"{_now()} {line}\n")

            async def _drain() -> None:
                # Read in fixed-size chunks and split lines ourselves. Line-based
                # iteration over StreamReader enforces a 64 KB limit and raises
                # "Separator is found, but chunk is longer than limit" on a single
                # long line (vCard PHOTO, event ATTACH, big DEBUG dump) — read()
                # has no such limit.
                assert proc.stdout is not None
                buf = b""
                while True:
                    # Inactivity timeout: abort only if vdirsyncer prints NOTHING
                    # for idle_timeout s (a genuine hang). A large sync keeps
                    # emitting per-item lines, so it's never killed just for taking
                    # a while — only a hard total cap (the old bug) did that.
                    chunk = await asyncio.wait_for(proc.stdout.read(65536),
                                                   timeout=idle_timeout)
                    if not chunk:
                        break
                    buf += chunk
                    nl = buf.find(b"\n")
                    while nl >= 0:
                        _emit(buf[:nl])
                        buf = buf[nl + 1:]
                        nl = buf.find(b"\n")
                    if len(buf) > LINE_CAP * 4:     # no newline yet: flush, don't grow
                        _emit(buf)
                        buf = b""
                if buf:
                    _emit(buf)
                await proc.wait()

            try:
                await _drain()
            except asyncio.TimeoutError:
                msg = (f"[CaCs] aborted: no output for {idle_timeout}s "
                       "(stuck, or the account is unreachable?)")
                lines.append(msg)
                rl.write(f"{_now()} {msg}\n")
            except asyncio.CancelledError:
                # Stop button / cancellation: fall through to the finally so the
                # child is killed, then re-raise to unwind the operation.
                msg = "[CaCs] aborted: cancelled — terminating vdirsyncer"
                lines.append(msg)
                rl.write(f"{_now()} {msg}\n")
                raise
            finally:
                # Always make sure the vdirsyncer child is dead. If it survives
                # (timeout/cancel/error), it keeps holding its status-DB lock and
                # the next sync fails with "database is locked".
                await self._kill(proc)
        return (proc.returncode if proc.returncode is not None else -1), lines

    @staticmethod
    async def _kill(proc: asyncio.subprocess.Process) -> None:
        """Terminate a (possibly hung) child so it releases its file locks.
        SIGKILL releases POSIX/SQLite locks at the kernel level immediately;
        the await is only to reap the zombie and is best-effort."""
        if proc.returncode is not None:
            return
        try:
            proc.kill()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=5)
        except (Exception, asyncio.CancelledError):
            pass

    def _unconnected_google(self, cfg: dict[str, Any], pair: str) -> list[str]:
        """Names of Google accounts in this pair that have no OAuth token yet."""
        p = cfg["pairs"][pair]
        accs = cfg["accounts"]
        svc = "cal" if p.get("service", "calendar") == "calendar" else "card"
        missing = []
        for aid in (p["a"], p["b"]):
            a = accs.get(aid, {})
            if a.get("kind") == "google":
                tok = os.path.join(confgen.TOKEN_DIR, f"acc_{aid}_{svc}.token")
                if not os.path.exists(tok):
                    missing.append(a.get("name", aid))
        return missing

    def _write_conf(self, path: str, text: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    def cancel(self) -> bool:
        """Cancel the currently-running operation (frees the lock)."""
        t = self._op_task
        if t is not None and not t.done() and not t.cancelling():
            t.cancel()
            return True
        return False

    # --- sync --------------------------------------------------------------
    async def run_sync_all(self, trigger: str = "scheduled") -> list[dict[str, Any]]:
        """Sync every configured pair as its own run (so runs are separated by pair)."""
        results = []
        for pid, p in self.store.get()["pairs"].items():
            if not p.get("collections"):
                continue
            try:
                results.append(await self.run_sync(pair=pid, trigger=trigger))
            except Exception:
                log.exception("sync of pair %s failed", pid)
        return results

    async def run_sync(self, pair: str | None = None, collection: str | None = None,
                       trigger: str = "scheduled") -> dict[str, Any]:
        async with self._lock:
            self.busy = True
            self.busy_since = time.time()
            try:
                if collection is not None:
                    return await self._run_sync_inner(pair, collection, trigger)
                # whole pair: sync each mapping as its own run, because direction
                # is per-mapping now and a vdirsyncer pair can't mix directions.
                shorts = [c[0] for c in self.store.get()["pairs"].get(pair, {})
                          .get("collections", []) if c]
                if not shorts:
                    return {"run_id": None, "status": "success", "rc": 0,
                            "counts": {"create": 0, "update": 0, "delete": 0},
                            "errors": [], "warnings": []}
                agg = {"create": 0, "update": 0, "delete": 0}
                errors: list[str] = []
                warnings: list[str] = []
                failed = False
                retried = False
                cancelled = False
                skipped = 0
                last_id = None
                for short in shorts:
                    r = await self._run_sync_inner(pair, short, trigger)
                    last_id = r.get("run_id") or last_id
                    for k in agg:
                        agg[k] += r.get("counts", {}).get(k, 0)
                    errors += r.get("errors", [])
                    warnings += r.get("warnings", [])
                    failed = failed or r.get("status") == "failed"
                    retried |= r.get("status") == "success_retry"
                    cancelled |= r.get("status") == "cancelled"
                    skipped += r.get("status") == "skipped"
                # Nothing ran: every mapping is being held back. Saying "success"
                # here would report a sync that never happened.
                status = ("failed" if failed
                          else "cancelled" if cancelled
                          else "skipped" if skipped == len(shorts)
                          else "success_retry" if retried else "success")
                return {"run_id": last_id, "status": status,
                        "rc": -1 if failed else 0, "counts": agg,
                        "errors": errors, "warnings": warnings}
            finally:
                self.busy = False
                self.busy_since = None
                self._op_task = None

    def _journal_hold(self, pair, collection):
        if clear_journal.blocked(self.db.path, pair, collection):
            return "unfinished Clear"
        if repair_journal.unfinished(self.db.path, pair, collection):
            return "unfinished UID repair"
        return None

    def linked_hold(self, pair: str | None, collection: str | None) -> str | None:
        """Exclude the selection itself: its journal authorizes legal resumes."""
        for pid, mapping in linked_mappings(self.store.get(), pair, collection):
            if hold := self._journal_hold(pid, mapping[0]):
                return hold
        return None

    def write_hold(self, pair: str | None, collection: str | None) -> str | None:
        if self.duplicates.blocked(pair, collection):
            return "contact duplicate operation"
        return self._journal_hold(pair, collection) or self.linked_hold(pair, collection)

    async def _run_sync_inner(self, pair: str | None, collection: str | None,
                              trigger: str) -> dict[str, Any]:
        vpair = vpair_name(pair, collection)
        if hold := self.write_hold(pair, collection):
            reason = f"{vpair}: {hold}; resume it before syncing"
            log.warning(reason)
            return {"run_id": None, "status": "skipped", "rc": 0,
                    "counts": {"create": 0, "update": 0, "delete": 0},
                    "errors": [], "warnings": [reason]}
        # A mapping whose credentials were rejected is held back on the schedule
        # only. Anything a person starts goes through, because that is how they
        # test a password they have just corrected.
        if trigger == "scheduled":
            until = self.blocked_until(vpair)
            if until is not None:
                log.info("%s: skipped — credentials rejected, %s", vpair,
                         "parked until a manual run" if until == math.inf
                         else f"next attempt in {_human_delay(int(until - time.time()))}")
                return {"run_id": None, "status": "skipped", "rc": 0,
                        "counts": {"create": 0, "update": 0, "delete": 0},
                        "errors": [], "warnings": []}

        cfg = self.store.get()

        run_id = self.db.start_run("sync", pair, trigger, _now(), collection=collection)
        log.info("sync run #%s started (pair=%s, collection=%s, trigger=%s)",
                 run_id, pair, collection, trigger)
        try:
            # Stop targets this mapping, never the scheduler or batch owner.
            self._op_task = asyncio.create_task(
                self._do_sync(run_id, cfg, pair, collection))
            return await self._op_task
        except asyncio.CancelledError:
            # Optional title enrichment runs after the result was committed.
            # A late Stop must not overwrite that result or send another alert.
            row = self.db.get_run(run_id)
            if row and row["status"] == "running":
                self.db.finish_run(run_id, status="cancelled", finished_at=_now(), rc=-1,
                                   n_create=0, n_update=0, n_delete=0, n_errors=0,
                                   log="Sync cancelled before completion.")
            if asyncio.current_task().cancelling():
                raise  # shutdown: do not advance to the next mapping
            row = self.db.get_run(run_id)
            return {"run_id": run_id, "status": row["status"], "rc": row["rc"],
                    "counts": {k: row["n_" + k] for k in ("create", "update", "delete")},
                    "errors": [], "warnings": []}
        except Exception as exc:
            reason = f"Internal sync error: {type(exc).__name__}"
            log.error("sync run #%s aborted: %s", run_id, reason)
            self.db.finish_run(
                run_id, status="failed", finished_at=_now(), rc=-1,
                n_create=0, n_update=0, n_delete=0, n_errors=1, log=reason)
            self._record_outcome(cfg, pair, collection, run_id, "failed", reason)
            return {"run_id": run_id, "status": "failed", "rc": -1,
                    "counts": {"create": 0, "update": 0, "delete": 0},
                    "errors": [reason], "warnings": []}

    async def _do_sync(self, run_id: int, cfg: dict[str, Any],
                       pair: str | None, collection: str | None = None) -> dict[str, Any]:
        # Each mapping syncs as its own vdirsyncer pair so read_only matches this
        # mapping's direction (per-mapping bisync/one-way).
        vpair = vpair_name(pair, collection)
        conf, secret_env = confgen.generate(cfg, only_pair=pair, only_collection=collection)
        self._write_conf(CONFIG_FILE, conf)

        if cfg.get('pairs', {}).get(pair, {}).get('service') == 'contacts':
            from dup_local import active_links, Local
            for scope in active_links(cfg, pair, collection):
                Local(cfg, scope).links()
                self.duplicates.backend().targets(cfg, 'scan', dict(pair=scope[0], collection=scope[1]))
        guard = contact_guard.command(cfg, pair, collection, self.db, secret_env,
                                      confgen.STATUS_PATH)
        cmd = (guard or ["vdirsyncer"]) + ["-v", "INFO", "-c", CONFIG_FILE, "sync", vpair]
        rc, lines = await self._exec(cmd, secret_env, run_id)

        # First sync of this mapping (no cache) or after a direction change:
        # vdirsyncer keys its cache on collections + storage configs (incl.
        # read_only) and refuses to sync until re-discovered. Run discover once
        # for this scoped config, then retry. (Uses this mapping's own pair name,
        # so it never clobbers the shared `<pid>.collections` register cache.)
        if rc != 0 and any("vdirsyncer discover" in l for l in lines):
            _, dsc = await self._exec(["vdirsyncer", "-v", "INFO", "-c", CONFIG_FILE,
                                       "discover", vpair], secret_env, run_id)
            rc, lines = await self._exec(cmd, secret_env, run_id)
            # Keep discover's output: when it is discovery that fails, the sync
            # that follows only repeats "please run vdirsyncer discover" and the
            # real cause (a 401, a renamed collection) would be dropped here.
            lines = dsc + ["", "----- sync after discover -----"] + lines

        # "Storage … was completely emptied": vdirsyncer's guard against deleting
        # a side to match one that lost all items vs the last status. This is what
        # happens right after Clear (a side was deliberately emptied). Reset this
        # mapping's status and retry once — with no status the sync is create-only
        # (it re-mirrors from the other side and can't delete anything), so this
        # is safe and is exactly the clear-then-sync workflow.
        if not guard and rc != 0 and any("was completely emptied" in l for l in lines):
            removed = clear_mod._reset_sync_status(pair, collection)
            log.info("sync run #%s: a side was emptied — reset status (%s file(s)) "
                     "and retrying as a fresh first sync", run_id, len(removed))
            rc, lines = await self._exec(cmd, secret_env, run_id)

        parsed = parser.parse_sync_output(lines)

        rejected = auth_failure(lines)
        retried = not guard and sync_attempts.should_retry(rc, parsed, rejected)
        final = parsed
        if retried:
            dbg = ["vdirsyncer", "-v", "DEBUG", "-c", CONFIG_FILE, "sync", vpair]
            first_rc = rc
            rc, dlines = await self._exec(dbg, secret_env, run_id)
            final = parser.parse_sync_output(dlines)
            rejected = auth_failure(dlines)
            parsed = sync_attempts.merge(parsed, final)
            # Keep both attempts visible even if verbose DEBUG output hits the cap.
            # Reserve space for both headers and the two truncation notices.
            half = (housekeeping(cfg)["run_log_kb"] - 1) // 2
            lines = [f"----- INFO rc={first_rc} -----", join_log(lines, half),
                     f"----- DEBUG rc={rc} -----", join_log(dlines, half)]

        # Only the last attempt determines success. Earlier skips cannot explain
        # a later non-zero exit; a rejected login is never just an item skip.
        skip_only = rc == 1 and final.skipped
        failed = bool(rejected or final.errors or (rc != 0 and not skip_only))
        if failed and not parsed.errors:
            parsed.errors.append(rejected or f"vdirsyncer exited with code {rc}")
        status = "failed" if failed else "success_retry" if retried else "success"

        destinations = ConfigStore.activity_destinations(cfg, pair, collection)
        enrich_items: list[dict[str, Any]] = []
        for act in parsed.activities:
            info = destinations.get(act.dest_storage, {})
            short = info.get("collection_short") or act.collection
            act_id = self.db.add_activity(run_id, _now(), {
                "action": act.action,
                "ident": act.ident,
                "pair": info.get("pair"),
                "collection": short,
                "collection_label": info.get("collection_label") or short,
                "src_name": info.get("src_name"),
                "src_kind": info.get("src_kind"),
                "dst_name": info.get("dst_name"),
                "dst_kind": info.get("dst_kind"),
            })
            # deletes can't be enriched (item is gone); only create/update
            if act.action != "delete" and info.get("pair_id"):
                enrich_items.append({"activity_id": act_id, "pair_id": info["pair_id"],
                                     "collection": short, "uid": act.ident})

        # log skipped items too, so they're visible in the Activity feed (with the
        # server's reason). Titles backfill later via "Resolve names".
        for sk in parsed.skipped:
            info = destinations.get(sk.dest_storage, {})
            self.db.add_activity(run_id, _now(), {
                "action": "skip",
                "ident": sk.ident,
                "pair": info.get("pair"),
                "collection": info.get("collection_short") or sk.collection,
                "collection_label": info.get("collection_label") or sk.collection,
                "subtitle": f"skipped — {_short_reason(sk.reason)}",
                "src_name": info.get("src_name"),
                "src_kind": info.get("src_kind"),
                "dst_name": info.get("dst_name"),
                "dst_kind": info.get("dst_kind"),
            })

        counts = parsed.counts
        n_errors = len(parsed.errors)
        block_note = self._note_auth(vpair, pair, collection, status, rejected)

        skip_note = ""
        if parsed.skipped:
            shown = ", ".join(f"{s.ident} ({_short_reason(s.reason)})" for s in parsed.skipped[:25])
            more = "" if len(parsed.skipped) <= 25 else f" … +{len(parsed.skipped) - 25} more"
            skip_note = (f"[CaCs] Skipped {len(parsed.skipped)} item(s) the server "
                         f"rejected — already present or refused (e.g. iCloud already "
                         f"has the event, or won't accept it): {shown}{more}\n\n")

        self.db.finish_run(
            run_id, status=status, finished_at=_now(), rc=rc,
            n_create=counts["create"], n_update=counts["update"],
            n_delete=counts["delete"], n_errors=n_errors,
            log=block_note + skip_note + self._run_log(lines),
        )
        self.prune()

        new_etag = any(w.startswith("New contact ETag hold") for w in parsed.warnings)
        held = guard and (new_etag or any(w.startswith(("New contact UID loop", "Contact UID guard held",
                                                       "Contact ETag hold")) for w in parsed.warnings))
        if held:
            log.warning("sync run #%s: contact UID guard active, review held cards", run_id)
            al = cfg.get("alerts", {})
            if (al.get("apprise_urls") and al.get("on_failure", True)
                    and (new_etag or any(w.startswith("New contact UID loop") for w in parsed.warnings))):
                try:
                    if new_etag:
                        alerts.notify(al["apprise_urls"], "⚠ CaCs: contact ETag hold",
                                      f"Run #{run_id}: affected contacts held. Scan the mapping in "
                                      "Duplicates to review. Do not reset sync state.", kind="warning")
                    else:
                        alerts.notify(al["apprise_urls"], "⚠ CaCs: contact UID change",
                                      f"Run #{run_id}: possible duplicate loop. Affected cards are held "
                                      "on this mapping. Review before resetting sync state.", kind="warning")
                except Exception:
                    log.warning("sync run #%s: contact hold alert could not be sent", run_id)
        if failed or (not held and not parsed.skipped):
            reason = rejected or (parsed.errors[0] if parsed.errors else None)
            self._record_outcome(cfg, pair, collection, run_id, status, reason)


        # best-effort: fetch human titles/dates for changed items (never fatal)
        if enrich_items:
            try:
                await asyncio.wait_for(
                    enrich.enrich(self.store, self.db, enrich_items, cfg=cfg), timeout=90)
            except Exception:
                log.debug("enrichment skipped/failed", exc_info=True)

        log.info("sync run #%s done: %s (rc=%s, +%s ~%s -%s, %s errors, %s skipped)",
                 run_id, status, rc, counts["create"], counts["update"],
                 counts["delete"], n_errors, len(parsed.skipped))
        return {
            "run_id": run_id, "status": status, "rc": rc,
            "counts": counts, "errors": parsed.errors, "warnings": parsed.warnings,
            "skipped": len(parsed.skipped),
        }

    # --- item counts (read-only inventory) ---------------------------------
    async def count_items(self, pair: str | None = None,
                          trigger: str = "manual") -> dict[str, Any]:
        """Count the items present on both sides of every mapping, so the UI and
        the logs show the real stock (e.g. 412 contacts on iCloud vs Google).

        The result is stored (dashboard shows it without re-counting) and, on a
        scheduled check, drift between the two sides raises a notification."""
        async with self._lock:
            self.busy = True
            self.busy_since = time.time()
            self._op_task = asyncio.current_task()
            run_id = None
            try:
                run_id = self.db.start_run("counts", pair, trigger, _now())
                res = await asyncio.wait_for(
                    counts_mod.count_pairs(self.store, pair), timeout=600)
                text = counts_mod.summary_text(res)
                ok = not res.get("error")
                for line in text.splitlines():
                    log.info("counts: %s", line)
                if not pair:            # a full check is what the dashboard shows
                    counts_mod.save_last(res, trigger=trigger)
                if trigger == "scheduled":
                    self._maybe_count_alert(self.store.get(), res, run_id)
                self.db.finish_run(run_id, status="success" if ok else "failed",
                                   finished_at=_now(), rc=0 if ok else -1,
                                   n_create=0, n_update=0, n_delete=0,
                                   n_errors=0 if ok else 1, log=text)
                self.prune()
                return {"run_id": run_id, **res}
            except Exception as exc:
                if run_id is not None:
                    self.db.finish_run(run_id, status="failed", finished_at=_now(), rc=-1,
                                       n_create=0, n_update=0, n_delete=0, n_errors=1,
                                       log=f"Counting failed: {exc}")
                raise
            finally:
                self.busy = False
                self.busy_since = None
                self._op_task = None

    # --- diagnose a failing upload ----------------------------------------
    async def diagnose(self, pair: str, collection: str) -> dict[str, Any]:
        """Run one DEBUG sync of a mapping and surface the first failing item's
        request + the server's response body (which vdirsyncer logs at DEBUG for
        4xx but our normal runs suppress). Resets the status first so it actually
        attempts the upload (create-only, no deletes)."""
        async with self._lock:
            self.busy = True
            self.busy_since = time.time()
            self._op_task = asyncio.current_task()
            try:
                cfg = self.store.get()
                if pair not in cfg["pairs"]:
                    return {"status": "failed", "reason": "unknown pair", "detail": ""}
                if hold := self.write_hold(pair, collection):
                    return {"status": "failed", "reason": hold, "detail": ""}
                svc = cfg["pairs"][pair].get("service", "calendar")
                if svc == "contacts" and (hold := diag_mod.probe_hold(cfg, pair, collection)):
                    return {"status": "failed", "reason": hold, "detail": ""}
                run_id = self.db.start_run("diagnose", pair, "manual", _now(),
                                           collection=collection)

                # Contacts: probe what the (Google) target's CardDAV will accept,
                # by trying a few create variations (the real question, since
                # Google rejects even minimal valid vCards).
                if svc == "contacts":
                    res = await asyncio.wait_for(
                        diag_mod.probe_target(self.store, pair, collection), timeout=150)
                    summ = "; ".join(f"{r['label']}: {'OK' if r['ok'] else 'rejected'}"
                                     for r in res.get("results", []))
                    error = res.get("error")
                    self.db.finish_run(run_id, status="failed" if error else "success", finished_at=_now(),
                                       rc=-1 if error else 0, n_create=0, n_update=0, n_delete=0,
                                       n_errors=int(bool(error)), log=error or summ or "probe done")
                    self.prune()
                    if error:
                        res.update(status="failed", reason=error, detail="")
                    return {"mode": "probe", "run_id": run_id, **res}

                # Calendars (and anything else): capture the first failing item's
                # request + the server's response body from a DEBUG sync.
                vpair = vpair_name(pair, collection)
                conf, secret_env = confgen.generate(cfg, only_pair=pair,
                                                     only_collection=collection)
                self._write_conf(CONFIG_FILE, conf)
                clear_mod._reset_sync_status(pair, collection)   # force a create attempt
                await self._exec(["vdirsyncer", "-v", "INFO", "-c", CONFIG_FILE,
                                  "discover", vpair], secret_env, run_id)
                rc, lines = await self._exec(["vdirsyncer", "-v", "DEBUG", "-c",
                                              CONFIG_FILE, "sync", vpair], secret_env, run_id)
                block, reason = _first_failure_block(lines)
                self.db.finish_run(run_id, status="success", finished_at=_now(), rc=rc,
                                   n_create=0, n_update=0, n_delete=0, n_errors=0,
                                   log=self._run_log(lines))
                self.prune()
                return {"mode": "capture", "run_id": run_id,
                        "reason": reason or "no failing upload captured",
                        "detail": block or "\n".join(lines[-80:])}
            finally:
                self.busy = False
                self.busy_since = None
                self._op_task = None

    def _record_outcome(self, cfg, pair, collection, run_id, status, reason):
        # Notification failures must not rewrite a committed sync result.
        try:
            incidents.record(self.db.path, cfg, pair, collection, run_id, status, reason)
        except Exception as exc:
            log.error("Could not record alert for run #%s (%s)", run_id, type(exc).__name__)

    def _maybe_count_alert(self, cfg: dict[str, Any], res: dict[str, Any],
                           run_id: int) -> None:
        """Notify when the two sides of a mapping hold a different number of
        items — and once more when that drift is gone. Identical drift is not
        re-sent, so a known difference alerts once, not every day."""
        al = cfg.get("alerts", {})
        urls = al.get("apprise_urls", [])
        if not urls or not al.get("on_drift", True):
            return
        sig = counts_mod.drift_signature(res)
        prev = counts_mod.load_last().get("drift_notified", "")
        if sig and sig != prev:
            rows = counts_mod.drift_rows(res)
            alerts.notify(urls,
                          f"⚠️ CaCs: {len(rows)} mapping(s) out of sync",
                          counts_mod.drift_body(res), kind="warning")
        elif not sig and prev:
            alerts.notify(urls, "✅ CaCs: item counts back in sync",
                          counts_mod.summary_text(res), kind="success")
        if sig != prev:
            counts_mod.save_last(res, trigger="scheduled",
                                 extra={"drift_notified": sig})

    # --- clear (destructive) -----------------------------------------------
    async def clear(self, pair: str, side: str, months: int, execute: bool,
                    collection: str | None = None, *, token: str | None = None,
                    confirmed: bool = False, names: dict | None = None) -> dict[str, Any]:
        async with self._lock:
            self.busy = True
            self.busy_since = time.time()
            self._op_task = asyncio.current_task()
            run_id = None
            self.busy_what = "clear"
            self.busy_pair = pair
            try:
                if self.duplicates.blocked(pair, collection):
                    raise ValueError("Finish duplicate maintenance first")
                if execute:
                    from dup_local import has_links
                    if has_links(self.store.get(), pair, collection):
                        raise ValueError('This address book contains linked contacts')
                    if hold := self.linked_hold(pair, collection):
                        raise ValueError(f"Resolve linked {hold} before clearing")
                    if repair_journal.unfinished(self.db.path, pair, collection):
                        raise ValueError("Resolve the unfinished UID repair before clearing")
                    if not token or confirmed is not True:
                        raise ValueError("A completed preview and confirmation are required")
                    run_id = self.db.start_run("clear", pair, "manual", _now(), collection=collection)
                res = await asyncio.wait_for(
                    clear_mod.run_clear(self.store, pair, side, months, execute, collection,
                                        db_path=self.db.path, token=token,
                                        confirmed=confirmed, names=names), timeout=900)
                if run_id is not None:
                    pending = res["stage"] != "done" or any(r["blocked"] for r in res["rows"])
                    status = "incomplete" if pending else "failed" if res["errors"] else "success"
                    fields = ("collection", "selected", "deleted", "outside", "protected", "invalid",
                              "unreadable", "changed", "failed", "pending", "reset", "blocked")
                    report = [" · ".join(f"{k}: {r[k]}" for k in fields if k in r) for r in res["rows"]]
                    self.db.finish_run(
                        run_id, status=status, finished_at=_now(), rc=0 if status == "success" else -1,
                        n_create=0, n_update=0, n_delete=res["deleted_now"], n_errors=len(res["errors"]),
                        log=self._run_log([f"Clear on side {side}: {res['deleted']} of {res['count']} "
                                           f"deleted across all blocks ({status}).", *report, *res["errors"]]))
                    res["run_id"] = run_id
                return res
            except (asyncio.CancelledError, Exception) as exc:
                cancelled = isinstance(exc, asyncio.CancelledError)
                if run_id is not None:
                    status = "cancelled" if cancelled else "incomplete" if isinstance(exc, TimeoutError) else "failed"
                    self.db.finish_run(run_id, status=status, finished_at=_now(), rc=-1,
                                       n_create=0, n_update=0, n_delete=0, n_errors=int(not cancelled),
                                       log=f"Clear interrupted ({type(exc).__name__}). Check Clear progress before resuming.")
                raise
            finally:
                self.busy = False
                self.busy_since = None
                self._op_task = None
                self.busy_what = None
                self.busy_pair = None

    # --- resolve activity titles (read-only backfill) ----------------------
    async def resolve_names(self, pair: str | None = None,
                            collection: str | None = None) -> dict[str, Any]:
        async with self._lock:
            self.busy = True
            self.busy_since = time.time()
            self._op_task = asyncio.current_task()
            try:
                if pair:
                    return await asyncio.wait_for(
                        enrich.resolve(self.store, self.db, pair, collection), timeout=600)
                total, errs = 0, []
                for pid in self.store.get()["pairs"]:
                    try:
                        r = await asyncio.wait_for(
                            enrich.resolve(self.store, self.db, pid), timeout=600)
                        total += r["resolved"]
                        errs += r["errors"]
                    except asyncio.TimeoutError:
                        errs.append(f"{pid}: timed out")
                return {"resolved": total, "errors": errs}
            finally:
                self.busy = False
                self.busy_since = None
                self._op_task = None

    # --- fix long UIDs (rewrites items) ------------------------------------
    async def fix_uids(self, pair: str, side: str, collection: str | None,
                       threshold: int, execute: bool, continuation: str | None = None) -> dict[str, Any]:
        async with self._lock:
            self.busy = True
            self.busy_since = time.time()
            self._op_task = asyncio.current_task()
            run_id = None
            self.busy_what = "repair"
            self.busy_pair = pair
            try:
                if self.duplicates.blocked(pair, collection):
                    raise ValueError("Finish duplicate maintenance first")
                if execute:
                    from dup_local import has_links
                    if has_links(self.store.get(), pair, collection):
                        raise ValueError('This address book contains linked contacts')
                    if hold := self.linked_hold(pair, collection):
                        raise ValueError(f"Resolve linked {hold} before repairing UIDs")
                    if clear_journal.blocked(self.db.path, pair, collection):
                        raise ValueError("Resume Clear before repairing UIDs")
                    run_id = self.db.start_run("repair", pair, "manual", _now(),
                                               collection=collection)
                res = await asyncio.wait_for(
                    fixuids.run_fix(self.store, pair, side, collection, threshold, execute,
                                    db_path=self.db.path, continuation=continuation),
                    timeout=900)
                if run_id is not None:
                    status = ("failed" if res["errors"] or res["conflicts"] else
                              "incomplete" if res["pending"] or not res["complete"] else "success")
                    self.db.finish_run(
                        run_id, status=status,
                        finished_at=_now(), rc=-1 if status == "failed" else 0,
                        n_create=0, n_update=res["fixed_now"],
                        n_delete=0, n_errors=len(res["errors"]),
                        log=(f"Rewrote {res['fixed_now']} over-long UID(s) on "
                             f"{res['account']} (>{res['threshold']} chars).\n"
                             f"Checked: {res['processed']}; pending: {res['pending']}; "
                             f"conflicts: {res['conflicts']}. Status: {status}.\n"
                             + "\n".join(res["errors"])))
                    res["run_id"] = run_id
                return res
            except asyncio.CancelledError:
                if run_id is not None:
                    self.db.finish_run(run_id, status="cancelled", finished_at=_now(), rc=-1,
                                       n_create=0, n_update=0, n_delete=0, n_errors=0,
                                       log="UID repair stopped. Check repair history before resuming.")
                raise
            except Exception as exc:
                if run_id is not None:
                    self.db.finish_run(run_id, status="failed", finished_at=_now(), rc=-1,
                                       n_create=0, n_update=0, n_delete=0, n_errors=1,
                                       log=f"Fix UIDs failed: {exc}")
                raise
            finally:
                self.busy = False
                self.busy_since = None
                self._op_task = None
                self.busy_what = None
                self.busy_pair = None

    # --- discover ----------------------------------------------------------
    async def discover(self, pair: str, list_all: bool = True) -> dict[str, Any]:
        async with self._lock:
            self.busy = True
            self.busy_since = time.time()
            self._op_task = asyncio.current_task()
            try:
                if self.duplicates.blocked(pair):
                    return {"status": "failed", "error": "Finish duplicate maintenance first"}
                return await self._discover_inner(pair, list_all)
            finally:
                self.busy = False
                self.busy_since = None
                self._op_task = None

    async def _discover_inner(self, pair: str, list_all: bool) -> dict[str, Any]:
        cfg = self.store.get()
        run_id = self.db.start_run("discover", pair, "manual", _now())
        try:
            return await self._do_discover(run_id, cfg, pair, list_all)
        except Exception as exc:
            log.exception("discover #%s aborted", run_id)
            self.db.finish_run(
                run_id, status="failed", finished_at=_now(), rc=-1,
                n_create=0, n_update=0, n_delete=0, n_errors=1,
                log=f"CaCs internal error: {exc}")
            return {"run_id": run_id, "status": "failed", "rc": -1,
                    "storages": {}, "error": str(exc)}

    async def _do_discover(self, run_id: int, cfg: dict[str, Any],
                           pair: str, list_all: bool) -> dict[str, Any]:
        p = cfg["pairs"][pair]
        accs = cfg["accounts"]

        def _side(aid: str, colls: list | None = None) -> dict[str, Any]:
            return {"account": aid, "name": accs.get(aid, {}).get("name", aid),
                    "collections": colls or []}

        # Fail fast (and clearly) if a Google account isn't connected yet —
        # otherwise vdirsyncer would try its own browser OAuth flow and hang.
        missing = self._unconnected_google(cfg, pair)
        if missing:
            msg = ("Not connected to Google: " + ", ".join(missing) +
                   ". Open the account and click 'Connect Google' first.")
            self.db.finish_run(run_id, status="failed", finished_at=_now(), rc=-1,
                               n_create=0, n_update=0, n_delete=0, n_errors=1, log=msg)
            return {"run_id": run_id, "status": "failed", "rc": -1, "error": msg,
                    "a": _side(p["a"]), "b": _side(p["b"])}

        conf, secret_env = confgen.generate(cfg, only_pair=pair, list_all=list_all)
        self._write_conf(DISCOVER_CONF, conf)

        cmd = ["vdirsyncer", "-v", "INFO", "-c", DISCOVER_CONF, "discover"]
        if list_all:
            cmd.append("--list")
        cmd.append(pair)

        rc, lines = await self._exec(cmd, secret_env, run_id)

        sa, sb = self.store.pair_storages(p)
        discovered = parser.parse_discover_output(lines, {sa, sb})
        diag = parser.parse_sync_output(lines)  # reuse error/warning classifier
        log_tail = "\n".join(lines[-30:])

        # If a side failed to discover, retry once at DEBUG (secrets redacted)
        # to capture the real traceback for the details panel.
        if list_all and (not discovered.get(sa) or not discovered.get(sb)):
            dbg = ["vdirsyncer", "-v", "DEBUG", "-c", DISCOVER_CONF, "discover", "--list", pair]
            _, dlines = await self._exec(dbg, secret_env, run_id)
            log_tail = "\n".join(dlines[-80:])
            if not diag.errors:
                diag = parser.parse_sync_output(dlines)

        # list-all prints the data before any possible abort -> consider it a
        # success as soon as at least one side was found.
        ok = bool(discovered) if list_all else (rc == 0)
        status = "success" if ok else "failed"
        self.db.finish_run(
            run_id, status=status, finished_at=_now(), rc=rc,
            n_create=0, n_update=0, n_delete=0, n_errors=0 if ok else 1,
            log=self._run_log(lines),
        )

        def colls_for(sn: str) -> list[dict[str, str]]:
            return [{"id": c.ident, "name": c.displayname} for c in discovered.get(sn, [])]

        out: dict[str, Any] = {
            "run_id": run_id, "status": status, "rc": rc,
            "a": _side(p["a"], colls_for(sa)),
            "b": _side(p["b"], colls_for(sb)),
            "errors": diag.errors, "warnings": diag.warnings,
            "log_tail": log_tail,
        }
        return out