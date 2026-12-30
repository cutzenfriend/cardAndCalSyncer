> [!WARNING]
> **CaCs writes to your live accounts.** A wrong sync direction, a bad mapping or
> the repair tools can delete or overwrite events and contacts, and there is no
> undo. Back up your data and test with a throwaway calendar or address book
> before you point it at anything you care about.

# CaCs · cardAndCalSyncer

Self-hosted, bidirectional sync for **calendars and contacts** between arbitrary
providers — a single Docker container with a **web UI**, an activity feed, logs
and alerts. An open-source alternative to services like SyncGene, with no
dependency on an external provider.

Under the hood it runs [vdirsyncer](https://github.com/pimutils/vdirsyncer); a
FastAPI service schedules the runs, generates the vdirsyncer configuration,
parses its output into a SQLite DB and shows everything in the browser.

## Features

- **Bidirectional or one-way** per pair (A→B / B→A, where the source side is kept read-only), any number of calendars/address books, mappable in the UI
- Supported providers:
  - **iCloud** (CalDAV/CardDAV, app-specific password → full write access)
  - **Google** (Google's CalDAV & CardDAV APIs, OAuth2)
  - **Microsoft / Outlook** and **any CalDAV/CardDAV server** (Nextcloud, Fastmail, mailbox.org, your own server …)
- **Web UI** (port 8080): dashboard, activity (what/when/where/source→target), runs, live logs
- **Installs on a phone.** Add it to the Home Screen and it opens without browser chrome, with its own icon and a tab bar within thumb reach. Light and dark follow the phone
- **Fully configurable in the UI**: accounts, pairs, discovery, mappings, interval
- **Login** with "stay signed in" and a guided first-time setup
- **Alerts** via [Apprise](https://github.com/caronc/apprise) (email, ntfy, Telegram, Discord …):
  each mapping reports its first failure and changes of cause immediately. Open
  incidents survive restarts. Reminders repeat every six hours by default (set
  the interval in Configuration), even for parked mappings. Only a confirmed
  success on that mapping clears the incident. **Item-count drift** is separate.
- **Automatic retry:** a transient or unknown sync failure gets one DEBUG sync
  attempt. This is a real sync, not a read-only probe. Runs show both attempts,
  combine reported changes and notify only on the final outcome.
- **Item counts** (Dashboard → *Count now*): lists both sides of every mapping and shows the real stock
  (e.g. `iCloud 412 vs Google 412 — in sync`, or `Δ +3`) plus totals per platform; written to the run log too.
  Runs **once a day on its own** (hour configurable) and **alerts** when the two sides of a mapping
  hold a different number of items — and once more when that is fixed
- **Housekeeping** keeps `/data` and `/logs` bounded on their own: the rolling vdirsyncer log
  rotates at a size you set, run history is capped, and the SQLite database is compacted so
  deleted history is actually handed back to the disk. All of it under *Configuration → Housekeeping*,
  with a *Clean up* button for right now
- **Rejected credentials are not retried into a throttle.** When a server turns a mapping away with
  a 401 or 403, that mapping is held back — 15 min, then 1 h, then 6 h, then parked — instead of
  knocking every interval. This matters on iCloud: changing your Apple ID password revokes every
  app-specific password, and an hour of failed sign-ins gets the account throttled, so iCloud then
  refuses even a *corrected* password for a while. The Dashboard says which mapping and why, and
  anything you start by hand ignores the hold, so a fixed password can be tested at once
- **Healthcheck**, logs in `docker logs` and a file, bind mounts, non-root container

Every release and what changed in it: [CHANGELOG.md](CHANGELOG.md).

## Screenshots

**Dashboard** — the last run, what has changed so far, and the real item count on both
sides of every mapping, with the ones that drifted apart called out:

![CaCs dashboard](docs/dashboard.png)

**Activity feed** — every change with its action, calendar, source → target and the resolved item title:

![CaCs activity feed](docs/activity.png)

**Sync-pair editor** — map iCloud and Google calendars, pick direction and conflict resolution:

![CaCs sync-pair configuration](docs/sync-pair.png)

## Quick start

The image is published on Docker Hub as
[`cutzenfriend/cardandcalsyncer`](https://hub.docker.com/r/cutzenfriend/cardandcalsyncer).
No `.env` file is needed — all settings live directly in the compose file.

```sh
# grab the compose file
curl -O https://raw.githubusercontent.com/cutzenfriend/cardAndCalSyncer/main/docker-compose.yml

# create the bind-mount directories (container runs as uid 1000)
sudo mkdir -p /opt/docker-volumes/cacs/{config,data,logs}
sudo chown -R 1000:1000 /opt/docker-volumes/cacs

docker compose up -d
```

Then open **http://<host>:8080** → create an admin account during first-time
setup → add accounts → create pairs → "Load collections" → map them →
"Save pair". Done.

### `docker-compose.yml`

```yaml
services:
  cacs:
    image: cutzenfriend/cardandcalsyncer:latest
    container_name: cacs
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      SYNC_INTERVAL: "300"        # seconds, changeable in the UI
      LOG_LEVEL: "INFO"
      # Optional admin bootstrap (otherwise first-time setup at /setup):
      # ADMIN_USERNAME: "admin"
      # ADMIN_PASSWORD: "change-me"
      # Optional alerts (comma-separated Apprise URLs):
      # APPRISE_URLS: "ntfy://ntfy.sh/my-topic"
    volumes:
      - /opt/docker-volumes/cacs/config:/config
      - /opt/docker-volumes/cacs/data:/data
      - /opt/docker-volumes/cacs/logs:/logs
    healthcheck:
      test: ["CMD","python","-c","import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://localhost:8080/health',timeout=3).status==200 else 1)"]
      interval: 30s
      timeout: 5s
      retries: 3
```

To update: `docker compose pull && docker compose up -d`.

## Setting up providers

| Provider | What you need |
|---|---|
| **iCloud** | Apple ID + **app-specific password** (appleid.apple.com → Sign-In & Security; 2FA required) |
| **Google** | OAuth client of type **"Web application"** from the Google Cloud Console; paste Client ID + secret, then click **"Connect Google"** — one browser consent, no CLI (see below) |
| **Microsoft/Outlook** | Only if the account allows CalDAV/CardDAV — server URL + credentials. **Microsoft 365 / Graph is not supported** (vdirsyncer doesn't speak Graph) |
| **CalDAV/CardDAV** (Nextcloud, Fastmail, your own server) | Server URL(s) + username/password (app password if applicable) |

### Connecting Google (one click)

1. In the [Google Cloud Console](https://console.cloud.google.com), **enable the
   APIs vdirsyncer uses** (these are *not* the "Calendar API" / "People API"):
   - **CalDAV API** — <https://console.cloud.google.com/apis/library/caldav.googleapis.com>
   - **CardDAV API** (only for contacts) — <https://console.cloud.google.com/apis/library/carddav.googleapis.com>
2. Create an OAuth client of type **Web application**.
3. Add an **Authorized redirect URI** — CaCs shows the exact value to use in the
   account dialog. It is `<base-url>/oauth/google/callback`.
4. In CaCs: add a Google account, paste **Client ID** + **Client secret**, save,
   reopen it and click **Connect Google**. Approve the consent screen — done.
   CaCs stores the token itself; no CLI, no copying files.

> If discovery returns **0 Google collections** with `accessNotConfigured` in the
> details, you skipped step 1 — enable the CalDAV (and CardDAV) API, wait a minute,
> and retry.

> **Redirect URI rule (Google):** Google only accepts redirect URIs that are
> `https://…` or `http://localhost` / `http://127.0.0.1`. A **LAN IP**
> (`http://192.168.x.x:port`) is **always rejected** — so don't register that.

**Local / LAN setup (no domain, no HTTPS, no tunnel):**

1. In *Configuration → General*, set **Public base URL** to
   `http://localhost:<the host port you published>` (e.g. `http://localhost:9119`) and save.
2. Register exactly `http://localhost:9119/oauth/google/callback` in your Google
   "Web application" OAuth client (the account dialog shows the exact URI).
3. Add the Google account, paste Client ID + secret, save, reopen, click **Connect Google**.
   A new tab opens Google's consent screen.
4. After approving, your browser is redirected to that `localhost` URL. If CaCs
   isn't reachable at `localhost` from that browser, the tab shows a "can't
   connect" page — that's expected. **Copy the full address from the address bar**
   and paste it into the **Finish connection** box. Done.

(If you browse CaCs from the same host, or via an HTTPS reverse proxy whose URL
you put in Public base URL, the redirect completes automatically and you can skip
the copy-paste.) The token is refreshed automatically afterwards — one-time step.

## Interface

| Page | Content |
|---|---|
| **Dashboard** | status, next run, totals, recent runs & activity, manual sync, pause, and **Item counts** — how many items each side of every mapping actually holds, with per-platform totals; the last result (manual or from the daily check) is shown on load |
| **Activity** | each object: time · action (created/updated/deleted) · pair · **calendar name** · **source → target** · item (title + date when resolvable, else UID). Filter by action/pair/time window, clear the log, and **Resolve names** to backfill titles by matching UIDs against the calendars |
| **Runs** | every sync/discover with counts, status, rc and the full log |
| **Logs** | live tail of `vdirsyncer.log` |
| **Configuration** | accounts, sync pairs, discovery/mappings, interval, alerts, login |

### On a phone

The interface is one app, not a desktop page squeezed onto a phone. Below 680 px the five
sections leave the top bar and become a tab bar at the bottom of the screen, tables stack
into rows instead of scrolling sideways, controls grow to the 44 pt touch target, and
everything keeps clear of the notch and the home indicator.

To install it on an iPhone or iPad: open CaCs in Safari, tap **Share → Add to Home Screen**.
It then launches like any other app, and signing in stays signed in — there is no address
bar to sign in from again. Android and desktop Chrome offer the same through **Install app**.

Two things to know:

- **Add to Home Screen works over plain `http://` on your LAN.** No certificate needed.
- **Offline behaviour needs `https://`.** The service worker that caches the interface and
  shows "cannot reach the server" instead of a browser error only runs on a secure page, so
  it stays switched off until CaCs is served over HTTPS — behind a reverse proxy, say.
  Everything else works either way.

The app icon is generated, not drawn by hand: `python3 tools/make-icons.py app/static/icons`
re-renders every size from one script with no dependencies. Re-run it only if the mark or
the accent colour changes; the PNGs it writes are committed.

### Reviewing duplicate contacts

Two-way iCloud / Google contact sync now [holds suspicious UID changes](docs/contact-guard.md)
**before** they can turn a replacement into a delete and a new upload. A hold
is not a cleanup: check the run warnings, even after a successful sync.

1. Open **Duplicates**, select the linked address books and scan. Scanning does
   not change remote contacts. A copy on each side is normally a mirror, not
   a reason to delete one. A one-way backup is not a source for the merge.
2. Compare the suggested cards. Check your personal card on the device and
   protect it explicitly: not all providers expose the “Me” marker over CardDAV.
   Choose a keeper for each affected book and resolve conflicting fields. For
   matches to an account email, protect one personal card per affected book.
   Remove temporary identifying notes before scanning again. When the two UIDs
   differ, explicitly confirm that both cards belong to the same person. Review
   both UIDs in the preview. The link keeps both originals under their native
   UIDs; a shared name or email alone never creates a link.
3. Review the proposed changes before confirming. Keep a separate provider
   backup. The local operation archive contains personal information; restrict
   access to `/data/backups/duplicates/` and any downloaded ZIPs. Do not send
   them with public bug reports.
4. Check the operation history before resuming interrupted work. Affected
   mappings are held independently of the global schedule. Do not clear the
   sync cache or switch to an older version while work is pending. Other
   clients can still change cards, so avoid editing during cleanup.

After a merge or restore, the affected UIDs (including keepers) are frozen on
linked one-way contact mirrors. Their archived copies survive, but future edits
to these UIDs will not propagate to the mirror. Backups expire after 90 days by
default unless pinned or unfinished. A ZIP is not a full app snapshot: retain
the private journal and sync status too.

Installation does **not** start a cleanup. Review the first sync and the next
cycle after a cleanup. A container rollback cannot reverse provider writes.

## Notes & limitations

- **No true real-time** — iCloud CalDAV offers no push. CaCs polls on an
  interval (default 300 s, down to 30 s) and transfers only deltas via sync token.
- **Initial sync / duplicates:** vdirsyncer matches by UID, not by name.
  For contacts, use the review steps above. To rebuild a disposable mirror
  from a verified source, set the pair to **one-way (A→B)** and use
  **Configuration → pair → Clear B…** only if you intend to delete the target
  items permanently. Back up the target yourself first. Complete the preview
  and confirm the selection. For a full clear, type each calendar or address
  book name. New or modified entries are not part of the confirmed selection.
  To check a setup without changing anything use **Load collections** instead.
- **Interrupted Clear:** resume from the same pair and side. The dashboard lists
  affected mappings; they stay paused until deletion and sync-state reset have
  finished. Do not remove the database or restore old sync state to bypass a
  hold. No automatic backup or undo is provided.
- **Calendar dates:** Configuration → display time zone (default Europe/Berlin)
  controls newly resolved activity dates and Clear's local cutoff. Each month
  represents 30 days. The cutoff date and future events are included. Floating
  times keep their clock time; all-day dates do not shift. Ambiguous dates and
  series spanning protected dates are skipped by the windowed filter. Contacts
  have no date filter. No event times are rewritten on the server.
- **Google Contacts rejects creates of trashed UIDs:** when you delete/clear
  Google contacts they go to **Trash** for ~30 days and keep their UIDs, so a
  re-sync that re-creates them gets `400 INVALID_ARGUMENT` (Google's stand-in for
  "already exists"). Check Trash before trying to restore a missing contact.
  Do not empty it to force a sync. **Diagnose** is not a read-only check:
  it tests creating a real contact as-is and with a fresh UID.
- **iCloud rejects over-long UIDs:** iCloud returns 404 on upload for events
  with very long UIDs (e.g. 64-char Outlook/Exchange GlobalObjectIds), and
  vdirsyncer aborts the collection on the first failure. Use **Configuration →
  pair → Fix UIDs…** on the side that holds them (preview shows the count) to
  rewrite those to short UIDs. Continue each unfinished block explicitly (up to
  10,000 items per block). After a restart, select the same pair, side, calendar
  and threshold, preview again, then resume. The repair journal tracks writes
  across restarts. An unverified write or conflict pauses sync, diagnosis and
  Clear for that mapping. Check the original and the replacement manually if a
  conflict is reported; retrying does not force deletion. Providers must supply
  strong ETags and preserve the replacement content for automatic completion.
- **No date filter during sync:** vdirsyncer syncs whole collections, so an
  ongoing "ignore events older than X months" is **not possible**. The only
  date-based control is the one-time "newer than N months" option in the Clear tool.
- **Object titles:** vdirsyncer only logs an item's UID, so CaCs fetches the
  changed item's content from a server after each sync (best-effort) to show the
  real title + date. Deletes (the item is gone) and anything it can't fetch fall
  back to showing the UID.
- **Both sides must exist** — CaCs does not create new calendars, it maps existing ones.
- **Secrets** live only in `/data/cacs.json` (0600) and are passed to the
  subprocess via environment variables — **never** in the generated `vdirsyncer.conf`.

## Environment variables

Set these in the `environment:` block of your compose file (all optional):

| Variable | Purpose |
|---|---|
| `ADMIN_USERNAME`, `ADMIN_PASSWORD` | optional admin bootstrap (otherwise `/setup`) |
| `APPRISE_URLS` | comma-separated alert targets |
| `SYNC_INTERVAL` | start interval in seconds (changeable in the UI) |
| `LOG_LEVEL` | `INFO` (default) / `DEBUG` |
| `TZ` | timezone for the daily item-count check's hour (container default is UTC), e.g. `Europe/Berlin` |
| `CACS_LOG` | path of the rolling vdirsyncer log (default `/logs/vdirsyncer.log`) |

## Architecture

```
┌────────────────────────── cacs (1 container) ───────────────────────────┐
│  FastAPI ──scheduler──▶ vdirsyncer (subprocess) ──CalDAV/CardDAV/API──▶  │
│   │  │                       │ stdout/stderr        iCloud · Google ·     │
│   │  └─ web UI :8080         ▼                       Microsoft · DAV …    │
│   └─ SQLite (runs/activity) ◀─ log parser ─ generated vdirsyncer.conf     │
└───────────────────────────────────────────────────────────────────────────┘
   /config  generated conf      /data  DB · config · OAuth tokens · status     /logs
```

## Build from source

```sh
git clone https://github.com/cutzenfriend/cardAndCalSyncer.git
cd cardAndCalSyncer
docker build -t cacs:local .
```

Maintainers: publish only the tested Linux/amd64 archive via **Promote tested
Docker image** on the current tagged `main` commit. Verify the versioned image
before separately approving promotion of its registry manifest to `latest`.
See the [release checklist](docs/releases/v0.1.3-beta.md).

## License

MIT

## A note on AI

This project was built with the help of AI. If that bothers you, feel free not
to use it. :)