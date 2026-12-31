# CaCs · cardAndCalSyncer

CaCs syncs calendars and contacts between iCloud, Google and other CalDAV or
CardDAV servers. Run one Docker container and use the web UI to map collections,
choose one-way or two-way sync and review changes.

[GitHub Releases](https://github.com/cutzenfriend/cardAndCalSyncer/releases) · [Install](#installation) · [Providers](#setting-up-providers) · [Duplicates](#reviewing-duplicate-contacts) · [Warnings](#warnings-and-limitations) · [Screenshots](#screenshots) · [v0.1.8-beta release notes](docs/releases/v0.1.8-beta.md) · [Changelog](CHANGELOG.md)

> [!WARNING]
> **CaCs writes to live accounts.** A wrong direction, mapping or repair can
> overwrite or delete data. Rolling back the container cannot undo provider
> writes. Back up both sides and test with disposable collections first.

## Installation

Use Docker Compose on Linux/amd64. Save this as `docker-compose.yml` in a new
folder. It pins the [Docker Hub image](https://hub.docker.com/r/cutzenfriend/cardandcalsyncer)
to `v0.1.8-beta`. No `.env` file is required.

```yaml
services:
  cacs:
    image: cutzenfriend/cardandcalsyncer:v0.1.8-beta
    container_name: cacs
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      SYNC_INTERVAL: "300"        # seconds, changeable in the UI
      LOG_LEVEL: "INFO"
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

Create the bind mounts for the container user and start CaCs:

```sh
sudo install -d -o 1000 -g 1000 /opt/docker-volumes/cacs/config /opt/docker-volumes/cacs/data /opt/docker-volumes/cacs/logs
docker compose up -d
```

1. Open `http://<host>:8080` on a trusted network and create the admin account.
2. Add both accounts, create a pair and select **Load collections**. This only
   discovers existing calendars and address books.
3. Map the collections and check the direction before you select **Save pair**.
   One-way sync keeps the source read-only. Check the first run for warnings.

To upgrade, finish pending operations, back up `/data` and both providers,
then change the image tag and run `docker compose pull && docker compose up -d`.
Pulling alone keeps the pinned version.

## Setting up providers

| Provider | What you need |
|---|---|
| **iCloud** | Apple ID + **app-specific password** (appleid.apple.com → Sign-In & Security; 2FA required) |
| **Google** | OAuth client of type **"Web application"** from the Google Cloud Console; paste Client ID + secret, then click **"Connect Google"** — one browser consent, no CLI (see below) |
| **Microsoft/Outlook** | Only if the account allows CalDAV/CardDAV — server URL + credentials. **Microsoft 365 / Graph is not supported** (vdirsyncer doesn't speak Graph) |
| **CalDAV/CardDAV** (Nextcloud, Fastmail, your own server) | Server URL(s) + username/password (app password if applicable) |

### Connecting Google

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

## Reviewing duplicate contacts

Sync matches contacts by UID, not by name. Installation does not merge cards.
Two-way iCloud/Google sync [holds suspicious UID changes](docs/contact-guard.md).
Check run warnings even after a successful sync. A hold does not fix duplicates.

1. **Scan.** In **Duplicates**, select the linked address books. A scan does not
   change remote contacts. One copy per book is usually a mirror. A one-way
   backup is not a merge source.
2. **Protect your own card.** Check it on your device because CardDAV may omit
   the “Me” marker. For account email matches, protect one personal card per
   affected book. Remove temporary identifying notes before rescanning.
3. **Choose what to keep.** Pick a keeper per affected book and resolve field
   conflicts. To link cards with different UIDs, check both UIDs in the preview
   and confirm they belong to the same person. Each book keeps its original UID.
   A shared name or email alone never creates a link.
4. **Review the preview.** It lists the actual values the merge would add.
   Since v0.1.4-beta, harmless formatting differences in `EMAIL` and `TEL` no
   longer add redundant entries. For example, `+1 202 555 0100` and
   `+1-202-555-0100` count as one number with the same label. Different labels
   such as `HOME` and `WORK` stay separate. CaCs never guesses a country code.
5. **Confirm only after checking your provider backups.** Avoid editing cards
   in other clients during cleanup. If interrupted, check the operation history
   before resuming. Affected mappings stay on hold independently of the global
   schedule. Do not clear the sync cache or downgrade while work is pending.
   Review the next sync cycle.

### Contact photos

For a two-way iCloud ↔ Google contact pair, leave photo sync on to keep the
existing behavior, or keep photos separate. In separate mode, a new copy is
sent without the source photo and an update keeps the target card’s own photo.
This does not recover photos already lost or protect a deleted contact. One-way
backups are unaffected. Pause scheduling and discard old previews before
changing this setting. Switching back allows future writes to replace photos.

**If a contact changes without a new ETag**, Keep local mode compares the fresh
card with its unchanged counterpart. For ordinary contacts, equivalent shared
fields allow a local status refresh without a write. Uncertain contacts are held
while unrelated changes can proceed. Check the run warnings and scan the pair
in **Duplicates**. An ETag hold is not a UID link release. Do not clear the
sync state or run UID repair to bypass it.

Pause scheduling before reviewing **ETag holds**. For an eligible contact,
preview the configured conflict winner (the mapping overrides the pair).
Check the direction: confirming can replace shared fields on the other card,
including target-only notes, labels and numbers. Both originals are saved
before a write in `/data/backups/duplicates/etag-*.json` (private plain text,
not listed or pruned by the merge archive UI; secure these files and manage
their retention separately). Keep local preserves the target photo. If both cards already
show the intended information, you can instead explicitly accept their current
representations without writing either book. This records differences as the
baseline, not a permanent field exclusion: future edits can overwrite them.
Do not accept missing data. Review again after any interrupted write. Missing,
ambiguous or independently held identities are not routine conflicts. Neither
option releases one-way backup holds. With older holds, the original guard
cannot distinguish a previous UID hold on the same contact. A separate
confirmation also releases that possible hold. Cancel if the identity is
uncertain. Avoid concurrent edits: a provider that reuses ETags can hide an
edit between the last read and a conditional write.

**If a linked update is held**, pause sync and check both cards. In **Duplicates**,
scan the two-way mapping and look for **Held UID links**, even if there are no
remaining duplicates. Preview a single release only if both cards are correct.
Confirmation refreshes local sync state without writing to either provider.
[Review procedure and limitations](docs/contact-guard.md).

> [!IMPORTANT]
> After a merge or restore, linked one-way mirrors keep their archived copies
> but stop receiving edits for affected UIDs, **including keepers**.

Protect `/data/backups/duplicates/` and downloaded ZIPs. They contain personal
information and do not belong in public bug reports. Backups expire after 90 days
by default unless pinned or unfinished. A ZIP does not replace the private
journal and sync status. Keep a separate backup of `/data`.

## Interface

- **Dashboard** shows recent runs, manual sync, pause and item counts. Use
  **Count now** to compare both sides. Daily checks alert on count differences
  and recovery. Equal counts do not guarantee identical content.
- **Activity** lists changes by pair, collection and direction. Filter by action
  or time and use **Resolve names** to look up missing titles.
- **Runs** shows each sync or discovery attempt and its log. **Logs** streams
  `vdirsyncer.log`.
- **Configuration** manages accounts, pairs, schedules, login and alerts.
  **Housekeeping** controls log rotation, run retention and database cleanup.

On iOS, use Safari → **Share → Add to Home Screen**. In Chrome, choose
**Install app** where available. Serve CaCs over HTTPS for the offline page.

### Failures and alerts

A transient or unknown failure triggers one DEBUG retry. **The retry is a real
sync** and may write data. Runs shows both attempts and their combined changes.
Alerts reflect the final outcome.

After a 401 or 403, CaCs waits 15 minutes, then one hour, then six hours before
parking the mapping. Check credentials before a manual run, which bypasses the
hold. Changing your Apple ID password revokes app-specific passwords.

[Apprise](https://github.com/caronc/apprise) reports the first failure per
mapping and changes in cause. Incidents survive restarts. Reminders repeat every
six hours by default, even for parked mappings. Only a successful run for that
mapping clears the incident. Item-count alerts are separate.

## Warnings and limitations

- **No true real-time** — iCloud CalDAV offers no push. CaCs polls on an
  interval (default 300 s, down to 30 s) and transfers only deltas via sync token.
- **Initial sync / duplicates:** vdirsyncer matches by UID, not by name.
  For contacts, [review duplicates](#reviewing-duplicate-contacts). To rebuild a disposable mirror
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

## Screenshots

**Dashboard** — the last run, what has changed so far, and the real item count on both
sides of every mapping, with the ones that drifted apart called out:

![CaCs dashboard](docs/dashboard.png)

**Activity feed** — every change with its action, calendar, source → target and the resolved item title:

![CaCs activity feed](docs/activity.png)

**Sync-pair editor** — map iCloud and Google calendars, pick direction and conflict resolution:

![CaCs sync-pair configuration](docs/sync-pair.png)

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

FastAPI schedules [vdirsyncer](https://github.com/pimutils/vdirsyncer) runs and stores activity in SQLite.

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
git clone --branch v0.1.8-beta https://github.com/cutzenfriend/cardAndCalSyncer.git
cd cardAndCalSyncer
docker build -t cacs:local .
```

Maintainers: publish only the tested Linux/amd64 archive via **Promote tested
Docker image** on the current tagged `main` commit. Verify the versioned image
before separately approving promotion of its registry manifest to `latest`.
Publish the reviewed notes as a regular GitHub release marked Latest, keeping
`-beta` in the tag and title. Verify `/releases/latest` resolves to that tag.
This is independent of the Docker tag. See the [release checklist](docs/releases/v0.1.8-beta.md).

## License

MIT

## A note on AI

This project was built with the help of AI. If that bothers you, feel free not
to use it. :)