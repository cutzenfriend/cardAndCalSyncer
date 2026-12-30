"""CaCs – cardAndCalSyncer. Web UI + scheduler around vdirsyncer."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from zoneinfo import available_timezones

import clear_journal
import confgen
import counts as counts_mod

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               PlainTextResponse, RedirectResponse, Response)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from auth import COOKIE_NAME, REMEMBER_AGE, Auth
from db import Database
import repair_journal
import incidents
import runner as runner_mod
from runner import ROLLING_LOG, Runner
from store import ConfigStore

APP_NAME = "CaCs"
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
# vdirsyncer uses CalDAV (calendar scope) and CardDAV (carddav scope) for Google.
GOOGLE_SCOPES = ("https://www.googleapis.com/auth/calendar "
                 "https://www.googleapis.com/auth/carddav")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("cacs")

DATA_DIR = os.environ.get("CACS_DATA", os.environ.get("CALSYNC_DATA", "/data"))
DB_PATH = os.path.join(DATA_DIR, "cacs.db")
CONFIG_PATH = os.path.join(DATA_DIR, "cacs.json")
APP_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(APP_DIR, "static")


def _asset_version() -> str:
    """A short tag that changes whenever the interface's own files change.

    It hangs off every stylesheet and icon URL and names the service worker's
    cache, so a new image serves new assets instead of whatever the phone kept
    from the last one — and nobody has to remember to bump a number.
    """
    h = hashlib.sha256()
    for root, _, names in sorted(os.walk(STATIC_DIR)):
        for n in sorted(names):
            path = os.path.join(root, n)
            try:
                st = os.stat(path)
            except OSError:
                continue
            rel = os.path.relpath(path, STATIC_DIR)
            h.update(f"{rel}:{st.st_size}:{int(st.st_mtime)}|".encode())
    return h.hexdigest()[:10]


ASSET_V = _asset_version()

os.makedirs(DATA_DIR, exist_ok=True)
# Google returns the full granted scope on refresh; relax oauthlib's scope check
# for in-process fetches (enrichment, clear).
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")
db = Database(DB_PATH)
store = ConfigStore(CONFIG_PATH)
auth = Auth(store)
runner = Runner(db, store)
templates = Jinja2Templates(directory=os.path.join(APP_DIR, "templates"))
templates.env.globals["app_name"] = APP_NAME
templates.env.globals["asset_v"] = ASSET_V

_bg_tasks: set[asyncio.Task] = set()


class SchedulerState:
    next_run_at: float | None = None


sched = SchedulerState()


def _ready_to_sync(cfg: dict[str, Any]) -> bool:
    return any(p.get("collections") for p in cfg["pairs"].values())


async def _scheduler() -> None:
    await asyncio.sleep(5)
    while True:
        cfg = store.get()
        interval = max(30, int(cfg.get("interval_seconds", 300)))
        if cfg.get("sync_enabled", True) and _ready_to_sync(cfg):
            try:
                await runner.run_sync_all(trigger="scheduled")
            except Exception:
                log.exception("Scheduled sync failed")
        sched.next_run_at = time.time() + interval
        await asyncio.sleep(interval)


def _housekeeping() -> None:
    """Prune run history and hand SQLite's free pages back to the filesystem.

    Pruning on its own never shrinks the file: SQLite reuses freed pages in
    place, so a database pruned on every run still sits at its high-water mark.
    """
    try:
        runner.prune()
        freed = db.vacuum()
        if freed:
            log.info("housekeeping: reclaimed %d KB from the database", freed // 1024)
    except Exception:
        log.exception("Housekeeping failed")


async def _reminder_scheduler() -> None:
    # Independent of the sync schedule: a parked mapping still needs reminders.
    while True:
        try:
            incidents.remind(db.path, store.get())
        except Exception as exc:
            log.error("Could not check sync reminders (%s)", type(exc).__name__)
        await asyncio.sleep(60)


async def _counts_scheduler() -> None:
    """Run one item-count check per day, at the configured local hour.

    Wakes every 5 min and compares the configured hour with the clock, so a
    changed hour takes effect without a restart and a restart doesn't repeat a
    check that already ran today (the day is remembered in /data/counts.json).
    """
    await asyncio.sleep(60)
    while True:
        try:
            cfg = store.get()
            c = cfg.get("counts", {}) or {}
            hour = max(0, min(23, int(c.get("hour", 3))))
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            if (c.get("daily", True) and _ready_to_sync(cfg)
                    and now.hour == hour
                    and counts_mod.load_last().get("last_daily") != today):
                counts_mod.mark_daily(today)       # before the run: never loop on failure
                log.info("counts: daily check (hour %02d)", hour)
                await runner.count_items(trigger="scheduled")
                _housekeeping()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Daily item-count check failed")
        await asyncio.sleep(300)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # optional admin bootstrap via env (headless)
    if not auth.is_configured():
        u, p = os.environ.get("ADMIN_USERNAME"), os.environ.get("ADMIN_PASSWORD")
        if u and p:
            auth.set_admin(u, p)
            log.info("Admin created from ADMIN_USERNAME/ADMIN_PASSWORD")
    task = asyncio.create_task(_scheduler())
    _bg_tasks.add(task)
    _housekeeping()                       # one pass on boot, then daily
    ctask = asyncio.create_task(_counts_scheduler())
    reminders = asyncio.create_task(_reminder_scheduler())
    _bg_tasks.update((ctask, reminders))
    log.info("%s started – data dir: %s", APP_NAME, DATA_DIR)
    try:
        yield
    finally:
        task.cancel()
        ctask.cancel()
        reminders.cancel()
        await asyncio.gather(task, ctask, reminders, return_exceptions=True)
        _bg_tasks.difference_update((task, ctask, reminders))


app = FastAPI(title=APP_NAME, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# --- Auth guards -----------------------------------------------------------
class NeedsSetup(Exception): ...
class NeedsLogin(Exception): ...


@app.exception_handler(NeedsSetup)
async def _h_setup(request: Request, exc: NeedsSetup):
    return RedirectResponse("/setup", status_code=303)


@app.exception_handler(NeedsLogin)
async def _h_login(request: Request, exc: NeedsLogin):
    return RedirectResponse("/login", status_code=303)


def current_user(request: Request) -> str | None:
    return auth.verify_token(request.cookies.get(COOKIE_NAME))


def require_page(request: Request) -> str:
    if not auth.is_configured():
        raise NeedsSetup()
    u = current_user(request)
    if not u:
        raise NeedsLogin()
    return u


def require_api(request: Request) -> str:
    if not auth.is_configured():
        raise HTTPException(403, "Setup required")
    u = current_user(request)
    if not u:
        raise HTTPException(401, "Not signed in")
    return u


def _spawn(coro) -> None:
    t = asyncio.create_task(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)


def _require_idle() -> None:
    if runner.busy:
        secs = int(time.time() - runner.busy_since) if runner.busy_since else 0
        raise HTTPException(409, f"Another operation is running ({secs}s). "
                                 "Use Stop (top right) to cancel it, then retry.")


def _set_session(resp: Response, username: str, remember: bool) -> None:
    token = auth.make_token(username, remember)
    kw: dict[str, Any] = dict(httponly=True, samesite="lax", path="/")
    if remember:
        kw["max_age"] = REMEMBER_AGE
    resp.set_cookie(COOKIE_NAME, token, **kw)


def _status_payload() -> dict[str, Any]:
    cfg = store.get()
    last = db.last_run("sync")
    eta = max(0, int(sched.next_run_at - time.time())) if sched.next_run_at else None
    busy_for = int(time.time() - runner.busy_since) if runner.busy and runner.busy_since else None
    return {
        "busy": runner.busy,
        "busy_for": busy_for,
        "sync_enabled": cfg.get("sync_enabled", True),
        "interval_seconds": cfg.get("interval_seconds", 300),
        "next_run_in": eta,
        "ready": _ready_to_sync(cfg),
        "totals": db.stats(),
        "last_run": dict(last) if last else None,
        "auth_blocks": _auth_blocks(cfg),
        "duplicate_progress": (runner.duplicates.service.progress()
                               if runner.duplicates.service is not None else []),
        "duplicate_blocks": [
            f"{pair.get('name') or pid} · {(pair.get('labels') or {}).get(short) or short}"
            for pid, short in runner.duplicates.holds()
            for pair in [cfg["pairs"].get(pid, {})]
        ],
        "clear_blocks": [
            f"{pair.get('name') or pid} · {(pair.get('labels') or {}).get(short) or short}"
            for pid, short in clear_journal.holds(db.path)
            for pair in [cfg["pairs"].get(pid, {})]
        ],
    }


def _auth_blocks(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Mappings held back because the server rejected their credentials.

    Named with the pair and calendar the person configured, not the internal
    vdirsyncer pair, so the dashboard can say which account to go and fix.
    """
    out = []
    for b in db.auth_blocks():
        pair = cfg["pairs"].get(b["pair"] or "", {})
        retry = b["retry_at"]
        out.append({
            "vpair": b["vpair"],
            "pair": b["pair"],
            "pair_name": pair.get("name") or b["pair"],
            "collection": b["collection"],
            "attempts": b["attempts"],
            "since": b["first_at"],
            "parked": retry is None,
            "retry_in": None if retry is None else max(0, int(retry - time.time())),
        })
    return out


# --- Setup & login ---------------------------------------------------------
@app.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request):
    if auth.is_configured():
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(request, "setup.html")


@app.post("/api/setup")
async def api_setup(request: Request):
    if auth.is_configured():
        raise HTTPException(409, "Already configured")
    body = await request.json()
    u, p = (body.get("username") or "").strip(), body.get("password") or ""
    if len(u) < 2 or len(p) < 6:
        raise HTTPException(400, "Username min. 2, password min. 6 characters")
    auth.set_admin(u, p)
    resp = JSONResponse({"ok": True})
    _set_session(resp, u, remember=False)
    return resp


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if not auth.is_configured():
        return RedirectResponse("/setup", status_code=303)
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(request, "login.html")


@app.post("/api/login")
async def api_login(request: Request):
    body = await request.json()
    u, p = (body.get("username") or "").strip(), body.get("password") or ""
    if not auth.verify_password(u, p):
        raise HTTPException(401, "Wrong username or password")
    resp = JSONResponse({"ok": True})
    _set_session(resp, u, remember=bool(body.get("remember")))
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


# --- Google OAuth (in-app, one click) --------------------------------------
def _google_redirect_uri(request: Request) -> str:
    base = (store.get().get("base_url") or "").rstrip("/")
    if not base:
        base = str(request.base_url).rstrip("/")
    return base + "/oauth/google/callback"


def _write_google_token(acc_id: str, token: dict[str, Any]) -> None:
    """Write a vdirsyncer-compatible token file for both calendar and contacts."""
    os.makedirs(confgen.TOKEN_DIR, exist_ok=True)
    blob = {
        "access_token": token.get("access_token"),
        "token_type": token.get("token_type", "Bearer"),
        "refresh_token": token.get("refresh_token"),
        "scope": token["scope"].split() if isinstance(token.get("scope"), str)
        else token.get("scope"),
        "expires_in": token.get("expires_in"),
        "expires_at": time.time() + float(token.get("expires_in", 3600)),
    }
    for svc in ("cal", "card"):
        path = os.path.join(confgen.TOKEN_DIR, f"acc_{acc_id}_{svc}.token")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(blob, f)
        os.replace(tmp, path)


@app.get("/oauth/google/start")
def google_oauth_start(account: str, request: Request, _: str = Depends(require_page)):
    acc = store.account(account)
    if not acc or acc.get("kind") != "google":
        raise HTTPException(400, "Unknown Google account")
    if not acc.get("client_id") or not acc.get("client_secret"):
        raise HTTPException(400, "Set Client ID and Client secret first")
    params = urllib.parse.urlencode({
        "client_id": acc["client_id"],
        "redirect_uri": _google_redirect_uri(request),
        "response_type": "code",
        "scope": GOOGLE_SCOPES,
        "access_type": "offline",
        "prompt": "consent",
        "state": auth.sign({"acc": account}),
    })
    return RedirectResponse(f"{GOOGLE_AUTH_URL}?{params}", status_code=303)


async def _google_complete(request: Request, acc_id: str, code: str) -> None:
    """Exchange an auth code for tokens, store them, mark the account connected.

    Raises ValueError('unknown_account'|'no_refresh_token') for handled cases.
    """
    def available():
        for pid, pair in store.get()["pairs"].items():
            if acc_id in (pair.get("a"), pair.get("b")) and any(
                    p == pid for p, _ in runner.duplicates.active):
                raise ValueError("Finish duplicate maintenance before reconnecting")

    available()
    acc = store.account(acc_id)
    if not acc or acc.get("kind") != "google":
        raise ValueError("unknown_account")
    body = urllib.parse.urlencode({
        "code": code,
        "client_id": acc["client_id"],
        "client_secret": acc["client_secret"],
        "redirect_uri": _google_redirect_uri(request),
        "grant_type": "authorization_code",
    }).encode()
    req = urllib.request.Request(
        GOOGLE_TOKEN_URL, data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    def exchange():
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.load(r)

    token = await asyncio.to_thread(exchange)
    available()
    if store.account(acc_id) != acc:
        raise ValueError("Account changed during authorization")
    if not token.get("refresh_token"):
        raise ValueError("no_refresh_token")
    async with runner.duplicates.serial:
        await runner.duplicates.verify_google(acc_id, acc, token)
        if store.account(acc_id) != acc or runner.busy:
            raise ValueError("Account changed or sync busy. Try reconnecting later.")
        _write_google_token(acc_id, token)
    accounts = store.get()["accounts"]
    accounts[acc_id]["google_connected"] = True
    store.replace("accounts", accounts)
    log.info("Google account %s connected", acc_id)


def _parse_oauth_response(pasted: str) -> tuple[str | None, str | None]:
    """Extract (code, state) from a pasted full redirect URL or query string."""
    pasted = (pasted or "").strip()
    query = urllib.parse.urlparse(pasted).query or pasted
    params = urllib.parse.parse_qs(query)
    return (params.get("code", [None])[0], params.get("state", [None])[0])


@app.get("/oauth/google/callback")
async def google_oauth_callback(request: Request, _: str = Depends(require_page),
                          code: str | None = None, state: str | None = None,
                          error: str | None = None):
    if error:
        return RedirectResponse(f"/config?google=error&msg={urllib.parse.quote(error)}", status_code=303)
    data = auth.unsign(state)
    if not data or "acc" not in data or not code:
        return RedirectResponse("/config?google=error&msg=invalid_state", status_code=303)
    try:
        await _google_complete(request, data["acc"], code)
    except ValueError as e:
        return RedirectResponse(f"/config?google=error&msg={urllib.parse.quote(str(e))}", status_code=303)
    except Exception as exc:
        log.exception("Google OAuth exchange failed")
        return RedirectResponse(f"/config?google=error&msg={urllib.parse.quote(str(exc)[:120])}", status_code=303)
    return RedirectResponse("/config?google=connected", status_code=303)


@app.post("/api/google/finish")
async def google_finish(request: Request, _: str = Depends(require_api)):
    """Complete the connect by pasting the redirected URL (no-redirect-reachable case)."""
    body = await request.json()
    acc_id = body.get("account")
    if acc_id not in store.get()["accounts"]:
        raise HTTPException(400, "Unknown account")
    code, state = _parse_oauth_response(body.get("response", ""))
    if state:
        d = auth.unsign(state)
        if not d or d.get("acc") != acc_id:
            raise HTTPException(400, "State mismatch — start the connect again")
    if not code:
        raise HTTPException(400, "No 'code=' found in the pasted URL")
    try:
        await _google_complete(request, acc_id, code)
    except ValueError as e:
        msg = {"no_refresh_token": "No refresh token returned — revoke CaCs under your "
               "Google account's third-party access, then connect again.",
               "unknown_account": "Unknown account"}.get(str(e), str(e))
        raise HTTPException(400, msg)
    except Exception as exc:
        raise HTTPException(502, f"Token exchange failed: {exc}")
    return {"ok": True}


# --- HTML pages ------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, _: str = Depends(require_page)):
    return templates.TemplateResponse(request, "dashboard.html", {
        "status": _status_payload(),
        "runs": [dict(r) for r in db.list_runs(limit=10, kind="sync")],
        "activities": [dict(a) for a in db.recent_activities(limit=15)],
    })


_PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


@app.get("/duplicates", response_class=HTMLResponse)
def duplicates_page(request: Request, _: str = Depends(require_page)):
    books = []
    for key, pair in store.get()["pairs"].items():
        if pair.get("service") != "contacts":
            continue
        for mapping in pair.get("collections", []):
            if mapping and confgen.mapping_dirconf(mapping, pair)[0] == "both":
                books.append({"pair": key, "collection": mapping[0],
                              "label": f"{pair.get('name') or key} · {mapping[0]}"})
    return templates.TemplateResponse(request, "duplicates.html", {"books": books}, headers=_PRIVATE)


@app.post("/api/duplicates/{action}")
async def duplicates_action(action: str, request: Request, _: str = Depends(require_api)):
    from dup_api import WRITES, LOCAL
    if action not in WRITES | LOCAL | {"scan", "preview", "restore_preview", "protect", "release_preview", "release"}:
        raise HTTPException(404, "Unknown operation")
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        raise HTTPException(403, "Same-origin requests only")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "JSON required")
    try:
        data = await request.json()
    except ValueError:
        raise HTTPException(400, "Invalid JSON")
    if not isinstance(data, dict):
        raise HTTPException(400, "Expected an object")
    try:
        result = await runner.duplicates.run(action, data)
        return JSONResponse(result, headers=_PRIVATE)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    except Exception as exc:
        log.warning("Duplicate operation %s failed (%s)", action, type(exc).__name__)
        raise HTTPException(502, "Operation interrupted. Check duplicate history before continuing.")


@app.get("/api/duplicates/download/{token}")
async def download_duplicates(token: str, _: str = Depends(require_api)):
    import re
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", token):
        raise HTTPException(404, "Invalid backup")
    try:
        path = runner.duplicates.backend().download(token)
    except (ValueError, OSError, KeyError):
        raise HTTPException(404, "Backup unavailable")
    return FileResponse(path, filename=f"contacts-{token}.zip", media_type="application/zip",
                        headers=_PRIVATE)


@app.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request, _: str = Depends(require_page)):
    return templates.TemplateResponse(request, "runs.html", {
        "runs": [dict(r) for r in db.list_runs(limit=100)]})


@app.get("/runs/{run_id}", response_class=HTMLResponse)
def run_detail(run_id: int, request: Request, _: str = Depends(require_page)):
    run = db.get_run(run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    return templates.TemplateResponse(request, "run_detail.html", {
        "run": dict(run),
        "activities": [dict(a) for a in db.run_activities(run_id)]})


def _since(days: int | None) -> str | None:
    if not days or days <= 0:
        return None
    return (datetime.now().astimezone() - timedelta(days=days)).isoformat(timespec="seconds")


@app.get("/activity", response_class=HTMLResponse)
def activity_page(request: Request, action: str | None = None, pair: str | None = None,
                  days: int | None = None, _: str = Depends(require_page)):
    pairs = [p.get("name") or pid for pid, p in store.get()["pairs"].items()]
    return templates.TemplateResponse(request, "activity.html", {
        "activities": [dict(a) for a in db.recent_activities(
            limit=500, action=action, pair=pair, since=_since(days))],
        "f_action": action or "", "f_pair": pair or "", "f_days": days or 0, "pairs": pairs})


@app.get("/logs", response_class=HTMLResponse)
def logs_page(request: Request, _: str = Depends(require_page)):
    return templates.TemplateResponse(request, "logs.html")


@app.get("/config", response_class=HTMLResponse)
def config_page(request: Request, _: str = Depends(require_page)):
    return templates.TemplateResponse(request, "config.html", {
        "config": store.public_view()})


# --- API: status/config ----------------------------------------------------
@app.get("/api/status")
def api_status(_: str = Depends(require_api)):
    return _status_payload()


@app.get("/api/timezones")
def api_timezones(_: str = Depends(require_api)):
    return sorted(available_timezones())


@app.get("/api/config")
def api_get_config(_: str = Depends(require_api)):
    return store.public_view()


@app.post("/api/config")
async def api_save_config(request: Request, _: str = Depends(require_api)):
    body = await request.json()
    allowed = {k: body[k] for k in ("interval_seconds", "sync_enabled", "base_url", "alerts", "counts",
                                      "housekeeping", "display_timezone") if k in body}
    if "display_timezone" in allowed:
        zone = allowed["display_timezone"]
        if not isinstance(zone, str) or zone not in available_timezones():
            raise HTTPException(400, "Choose an IANA time zone, e.g. Europe/Berlin")
    if "alerts" in allowed:
        settings = allowed["alerts"]
        if not isinstance(settings, dict):
            raise HTTPException(400, "Invalid notification settings")
        hours = settings.get("reminder_hours", 6)
        if type(hours) is not int or not 1 <= hours <= 8760:
            raise HTTPException(400, "Reminder interval must be 1–8760 whole hours")
    cfg = store.save(allowed)
    return {"ok": True, "ready": _ready_to_sync(cfg)}


@app.post("/api/stats/reset")
def api_reset_stats(_: str = Depends(require_api)):
    n = db.reset_stats()
    return {"ok": True, "runs": n}


@app.post("/api/alerts/test")
async def api_test_alert(request: Request, _: str = Depends(require_api)):
    """Send a test notification to the given (or saved) Apprise URLs."""
    import alerts as al
    try:
        body = await request.json()
    except Exception:
        body = {}
    urls = body.get("apprise_urls")
    if urls is None:
        urls = store.get().get("alerts", {}).get("apprise_urls", [])
    urls = [u.strip() for u in (urls or []) if u and u.strip()]
    if not urls:
        raise HTTPException(400, "Add at least one Apprise URL first")
    if al.apprise is None:
        raise HTTPException(503, "Apprise is not installed in this image")
    ok = await asyncio.to_thread(
        al.notify, urls, f"{APP_NAME}: test notification",
        "This is a test from CaCs. If you can read this, your Apprise setup works.",
        kind="success")
    return {"ok": bool(ok), "count": len(urls)}


# --- API: accounts ----------------------------------------------------------
def _apply_secrets(target: dict[str, Any], incoming: dict[str, Any]) -> None:
    from store import SECRET_FIELDS
    for fld, val in incoming.items():
        if fld in SECRET_FIELDS and val == "__SET__":
            continue  # masked -> keep existing value
        target[fld] = val


def _clear_open(pid: str) -> bool:
    return ((runner.busy_what == "clear" and runner.busy_pair == pid)
            or clear_journal.blocked(db.path, pid))


def _repair_open(pid: str) -> bool:
    return ((runner.busy_what == "repair" and runner.busy_pair == pid)
            or repair_journal.unfinished(db.path, pid))


@app.post("/api/accounts")
async def api_save_account(request: Request, _: str = Depends(require_api)):
    body = await request.json()
    cfg = store.get()
    accounts = cfg["accounts"]
    acc_id = body.get("id") or secrets.token_hex(4)
    old = accounts.get(acc_id, {})
    acc = old.copy()
    # Do not silently add a kind to legacy accounts during password rotation:
    # Clear binds to the original serialized account identity.
    if acc_id not in accounts:
        acc["kind"] = "caldav"
    _apply_secrets(acc, {k: v for k, v in body.items() if k != "id"})
    changed = {key for key in old.keys() | acc.keys() if old.get(key) != acc.get(key)}
    runner.duplicates.check_config(account=acc_id, credentials_only=changed <= {"password", "client_secret"})
    identity_fields = ("kind", "url", "username", "cal_url", "card_url", "client_id",
                       "type", "collection", "token_file")
    identity_changed = any(old.get(k) != acc.get(k) for k in identity_fields)
    for pid, pair in cfg["pairs"].items():
        if acc_id not in (pair.get("a"), pair.get("b")):
            continue
        if "kind" in changed and pair.get("photo_policy") == "local":
            other = pair["b"] if pair["a"] == acc_id else pair["a"]
            kinds = (acc.get("kind"), accounts.get(other, {}).get("kind"))
            if kinds not in (("icloud", "google"), ("google", "icloud")):
                raise HTTPException(409, "Local contact photos require iCloud and Google accounts")
        if (identity_changed or old.get("name") != acc.get("name")) and _clear_open(pid):
            raise HTTPException(409, "Finish Clear before changing this account")
        from dup_local import has_links
        if identity_changed and has_links(cfg, pid):
            raise HTTPException(409, 'Cannot change accounts with linked contacts')
        if identity_changed and _repair_open(pid):
            raise HTTPException(409, "Finish UID repair before changing this account")
    accounts[acc_id] = acc
    store.replace("accounts", accounts)
    return {"ok": True, "id": acc_id, "config": store.public_view()}


@app.delete("/api/accounts/{acc_id}")
def api_del_account(acc_id: str, _: str = Depends(require_api)):
    cfg = store.get()
    used = [p.get("name") or pid for pid, p in cfg["pairs"].items()
            if acc_id in (p.get("a"), p.get("b"))]
    if used:
        raise HTTPException(409, f"Account is used by pair(s): {', '.join(used)}")
    accounts = cfg["accounts"]
    accounts.pop(acc_id, None)
    store.replace("accounts", accounts)
    return {"ok": True, "config": store.public_view()}


# --- API: pairs -------------------------------------------------------------
def _pair_binding(pair: dict[str, Any]) -> tuple:
    return (pair["a"], pair["b"], pair.get("service", "calendar"),
            [c[:3] for c in pair.get("collections", [])])


@app.post("/api/pairs")
async def api_save_pair(request: Request, _: str = Depends(require_api)):
    body = await request.json()
    cfg = store.get()
    a, b = body.get("a"), body.get("b")
    if a not in cfg["accounts"] or b not in cfg["accounts"]:
        raise HTTPException(400, "Unknown account")
    if a == b:
        raise HTTPException(400, "A and B must be different")
    direction = body.get("direction", "both")
    if direction not in ("both", "a_to_b", "b_to_a"):
        raise HTTPException(400, "Invalid direction")
    pairs = cfg["pairs"]
    pid = body.get("id") or secrets.token_hex(4)
    runner.duplicates.check_config(pid=pid, contacts=body.get("service") == "contacts")
    if pid in pairs and _clear_open(pid):
        raise HTTPException(409, "Finish Clear before changing this pair")
    default_conflict = body.get("conflict_resolution", "a wins")
    # Direction + conflict are per-mapping now. Materialise each collection as
    # [short, a, b, direction, conflict], falling back to the pair-level values
    # for entries saved before per-mapping settings existed.
    raw_colls = body.get("collections", pairs.get(pid, {}).get("collections", []))
    collections = []
    for c in raw_colls:
        if not c or len(c) < 3:
            continue
        c_dir = c[3] if len(c) >= 4 and c[3] in ("both", "a_to_b", "b_to_a") else direction
        c_conf = c[4] if len(c) >= 5 and c[4] in ("a wins", "b wins") else default_conflict
        collections.append([c[0], c[1], c[2], c_dir, c_conf])
    updated = {
        "name": body.get("name") or pid,
        "service": body.get("service", "calendar"),
        "a": a, "b": b,
        "direction": direction,                 # default for new mappings / fallback
        "conflict_resolution": default_conflict,
        "collections": collections,
        "labels": body.get("labels", pairs.get(pid, {}).get("labels", {})),
    }
    previous = pairs.get(pid, {})
    old_policy = previous.get("photo_policy", "sync")
    policy = body.get("photo_policy", old_policy)
    if policy not in ("sync", "local"):
        raise HTTPException(400, "Invalid contact photo policy")
    kinds = {cfg["accounts"][key].get("kind") for key in (a, b)}
    if (updated["service"] == "contacts" and kinds == {"icloud", "google"}
            and any(c[3] == "both" for c in collections)):
        updated["photo_policy"] = policy
    elif policy == "local":
        raise HTTPException(400, "Local photos require a two-way iCloud and Google contact mapping")
    if policy != old_policy:
        _require_idle()
    policy_only = (policy != old_policy and pid in pairs
                   and _pair_binding(previous) == _pair_binding(updated)
                   and all(confgen.mapping_dirconf(old, previous)[0] == new[3]
                           for old, new in zip(previous.get("collections", []), collections)))
    _check_linked_pair(pid, updated)
    if pid in pairs and _repair_open(pid):
        if _pair_binding(updated) != _pair_binding(pairs[pid]):
            raise HTTPException(409, "Finish UID repair before changing this pair's targets")
        if collections != pairs[pid].get("collections", []):
            repair_journal.migrate_mapping_ids(db.path, pid, pairs[pid])
    pairs[pid] = updated
    store.replace("pairs", pairs)
    # Pre-register collection mappings so a later sync works without a manual
    # discover. Skip it when the caller is about to run its own discover
    # (register=False, e.g. "Load collections") or when another op holds the
    # lock — otherwise this background discover grabs the lock and the caller's
    # very next request fails with "Another operation is running (0s)".
    if collections and not policy_only and body.get("register", True) and not runner.busy:
        _spawn(runner.discover(pid, list_all=False))  # register mappings
    return {"ok": True, "id": pid, "config": store.public_view()}


def _check_linked_pair(pid, updated):
    from dup_local import check_pair
    try:
        check_pair(store.get(), pid, updated)
    except ValueError as exc:
        raise HTTPException(409, 'Check linked contact mappings before changing pairs') from exc


@app.delete("/api/pairs/{pair_id}")
async def api_del_pair(pair_id: str, _: str = Depends(require_api)):
    runner.duplicates.check_config(pid=pair_id)
    _check_linked_pair(pair_id, None)
    if _clear_open(pair_id):
        raise HTTPException(409, "Finish Clear before removing this pair")
    if _repair_open(pair_id):
        raise HTTPException(409, "Finish UID repair before removing this pair")
    pairs = store.get()["pairs"]
    pairs.pop(pair_id, None)
    store.replace("pairs", pairs)
    return {"ok": True, "config": store.public_view()}


# --- API: clear one side (destructive) -------------------------------------
@app.get("/api/clear/active/{pair}")
def api_clear_active(pair: str, _: str = Depends(require_api)):
    if pair not in store.get()["pairs"]:
        raise HTTPException(400, "Unknown pair")
    return clear_journal.active(db.path, pair)


async def _do_clear(request: Request, execute: bool) -> dict[str, Any]:
    body = await request.json()
    if not isinstance(body, dict):
        raise HTTPException(400, "Invalid Clear request")
    pair, side = body.get("pair"), body.get("side")
    months = body.get("months", 0)
    collection = body.get("collection")
    token, names = body.get("token"), body.get("names", {})
    confirmed = body.get("confirmed") is True
    pairs = store.get()["pairs"]
    if not isinstance(pair, str) or pair not in pairs:
        raise HTTPException(400, "Unknown pair")
    if side not in ("a", "b"):
        raise HTTPException(400, "Invalid side")
    if type(months) is not int or not 0 <= months <= 24000:
        raise HTTPException(400, "Invalid month window")
    if months and pairs[pair].get("service", "calendar") != "calendar":
        raise HTTPException(400, "Contacts cannot be cleared by date")
    if collection is not None and not any(c and c[0] == collection for c in pairs[pair].get("collections", [])):
        raise HTTPException(400, "Unknown collection")
    if token is not None and (not isinstance(token, str) or not token.strip()):
        raise HTTPException(400, "Invalid Clear token")
    if execute and (not confirmed or not token):
        raise HTTPException(400, "Complete and confirm a preview first")
    if not isinstance(names, dict) or not all(isinstance(v, str) for v in names.values()):
        raise HTTPException(400, "Invalid confirmation names")
    _require_idle()
    try:
        return await runner.clear(pair, side, months, execute=execute, collection=collection,
                                  token=token, confirmed=confirmed, names=names)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except TimeoutError:
        raise HTTPException(504, "Clear timed out. Check progress before resuming.")
    except Exception as exc:
        raise HTTPException(502, f"Clear failed ({type(exc).__name__}). Check progress before resuming.")


@app.post("/api/clear/preview")
async def api_clear_preview(request: Request, _: str = Depends(require_api)):
    return await _do_clear(request, execute=False)


@app.post("/api/clear")
async def api_clear(request: Request, _: str = Depends(require_api)):
    return await _do_clear(request, execute=True)


# --- API: fix over-long UIDs (rewrites items) ------------------------------
@app.get("/api/repair-history/{pair}")
def api_repair_history(pair: str, _: str = Depends(require_api)):
    if pair not in store.get()["pairs"]:
        raise HTTPException(400, "Unknown pair")
    return repair_journal.history(db.path, pair)


async def _do_fix(request: Request, execute: bool) -> dict[str, Any]:
    body = await request.json()
    pair, side = body.get("pair"), body.get("side")
    collection = body.get("collection") or None
    threshold = int(body.get("threshold") or 0)
    if pair not in store.get()["pairs"]:
        raise HTTPException(400, "Unknown pair")
    if side not in ("a", "b"):
        raise HTTPException(400, "Invalid side")
    _require_idle()
    try:
        continuation = body.get("continuation")
        if continuation is not None and not isinstance(continuation, str):
            raise ValueError("Invalid continuation")
        return await runner.fix_uids(pair, side, collection, threshold, execute=execute,
                                     continuation=continuation)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:
        raise HTTPException(502, f"Fix UIDs failed: {exc}")


@app.post("/api/repair/preview")
async def api_repair_preview(request: Request, _: str = Depends(require_api)):
    return await _do_fix(request, execute=False)


@app.post("/api/repair")
async def api_repair(request: Request, _: str = Depends(require_api)):
    return await _do_fix(request, execute=True)


# --- API: actions -----------------------------------------------------------
@app.post("/api/discover")
async def api_discover(request: Request, _: str = Depends(require_api)):
    body = await request.json()
    pair = body.get("pair")
    if pair not in store.get()["pairs"]:
        raise HTTPException(400, "Unknown pair")
    _require_idle()
    return await runner.discover(pair, list_all=True)


@app.post("/api/counts")
async def api_counts(request: Request, _: str = Depends(require_api)):
    """Read-only inventory: how many items each side of every mapping holds."""
    body = {}
    try:
        body = await request.json()
    except Exception:
        pass
    pair = body.get("pair") or None
    if pair and pair not in store.get()["pairs"]:
        raise HTTPException(400, "Unknown pair")
    _require_idle()
    return await runner.count_items(pair)


@app.get("/api/counts/last")
def api_counts_last(_: str = Depends(require_api)):
    """The stored result of the last full check (manual or daily)."""
    return counts_mod.load_last() or {"rows": [], "totals": []}


@app.post("/api/diagnose")
async def api_diagnose(request: Request, _: str = Depends(require_api)):
    body = await request.json()
    pair, collection = body.get("pair"), body.get("collection")
    if pair not in store.get()["pairs"]:
        raise HTTPException(400, "Unknown pair")
    if not collection:
        raise HTTPException(400, "collection required")
    _require_idle()
    return await runner.diagnose(pair, collection)


@app.post("/api/sync")
async def api_sync(request: Request, _: str = Depends(require_api)):
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        pass
    _require_idle()
    pair = body.get("pair") or None
    collection = body.get("collection") or None
    if pair:
        if pair not in store.get()["pairs"]:
            raise HTTPException(400, "Unknown pair")
        if collection and (hold := runner.write_hold(pair, collection)):
            raise HTTPException(409, f"Resume the {hold} before syncing")
        _spawn(runner.run_sync(pair=pair, collection=collection, trigger="manual"))
    else:
        _spawn(runner.run_sync_all(trigger="manual"))
    return {"ok": True, "started": True}


@app.post("/api/resolve")
async def api_resolve(request: Request, _: str = Depends(require_api)):
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:
        pass
    _require_idle()
    return await runner.resolve_names(pair=body.get("pair") or None,
                                      collection=body.get("collection") or None)


@app.post("/api/activity/clear")
async def api_clear_activity(request: Request, _: str = Depends(require_api)):
    try:
        body = await request.json()
    except Exception:
        body = {}
    older = int(body.get("older_than_days") or 0)
    deleted = db.clear_activities(since=_since(older))
    return {"ok": True, "deleted": deleted}


@app.post("/api/cancel")
async def api_cancel(_: str = Depends(require_api)):
    return {"ok": True, "cancelled": runner.cancel()}


@app.post("/api/toggle")
async def api_toggle(request: Request, _: str = Depends(require_api)):
    body = await request.json()
    enabled = bool(body.get("enabled", True))
    store.save({"sync_enabled": enabled})
    return {"ok": True, "sync_enabled": enabled}


@app.post("/api/auth-blocks/release")
async def api_release_auth(request: Request, _: str = Depends(require_api)):
    """Let held-back mappings onto the schedule again.

    The hold exists so a wrong password is not retried into a throttle; once the
    password is corrected there is no reason to keep waiting it out.
    """
    body = await request.json() if await request.body() else {}
    vpair = (body or {}).get("vpair")
    n = 1 if vpair and db.clear_auth_block(vpair) else (0 if vpair else db.clear_auth_blocks())
    log.info("released %d held-back mapping(s)", n)
    return {"ok": True, "released": n}


# Reading the whole rolling log to show its last page would pull the entire
# file through memory on every poll of the auto-refreshing Logs view.
TAIL_WINDOW = 512 * 1024


def tail_lines(path: str, lines: int, window: int = TAIL_WINDOW) -> str:
    """The last `lines` lines of a file, read from the end."""
    with open(path, "rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - window))
        chunk = f.read()
    if size > window:                      # drop the partial first line
        chunk = chunk.split(b"\n", 1)[-1]
    text = chunk.decode("utf-8", "replace")
    return "\n".join(text.splitlines()[-lines:])


@app.get("/api/logs", response_class=PlainTextResponse)
def api_logs(lines: int = 400, _: str = Depends(require_api)):
    if not os.path.exists(ROLLING_LOG):
        return "No logs yet."
    return tail_lines(ROLLING_LOG, max(1, min(5000, lines)))


@app.get("/api/housekeeping")
def api_housekeeping(_: str = Depends(require_api)):
    """What the stored history currently costs on disk."""
    hk = runner_mod.housekeeping(store.get())
    logs = []
    for i in range(0, hk["log_keep"] + 1):
        p = ROLLING_LOG if i == 0 else f"{ROLLING_LOG}.{i}"
        try:
            logs.append(os.path.getsize(p))
        except OSError:
            pass
    size = db.size()
    return {"db_bytes": size["bytes"], "db_free": size["free"],
            "log_bytes": sum(logs), "log_files": len(logs),
            "runs": db.count_runs(), "settings": hk}


@app.post("/api/housekeeping/vacuum")
def api_vacuum(_: str = Depends(require_api)):
    """Hand the database's free pages back to the filesystem."""
    runner.prune()
    freed = db.vacuum(min_free_ratio=0.0)
    return {"ok": True, "freed_bytes": freed, "db_bytes": db.size()["bytes"]}


# --- Installed-app plumbing ------------------------------------------------
# The manifest is fetched without the session cookie, and the worker only
# controls what sits under its own path — so both stay public and at the root.
@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest():
    return FileResponse(os.path.join(STATIC_DIR, "manifest.webmanifest"),
                        media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(os.path.join(STATIC_DIR, "sw.js"),
                        media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse(os.path.join(STATIC_DIR, "icons", "icon-32.png"),
                        media_type="image/png")


@app.get("/health")
def health():
    return JSONResponse({"status": "ok"})