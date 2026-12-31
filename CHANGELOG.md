# Changelog

What changed in each release, and why it matters. Dates are the day the release
was published. While CaCs is in beta the patch number moves for everything;
nothing here promises a stable interface yet.

## v0.1.8-beta — 2026-12-31

- Resolve eligible ETag holds individually in Duplicates. Preview the mapping’s
  conflict winner or accept both current representations without a remote write.
- Protect independent UID holds, keep local photos separate and compare more
  equivalent contact representations without ignoring unknown properties.

## v0.1.7-beta — 2026-12-30

- Keep other contacts syncing when an ordinary contact changes without a new
  ETag in Keep local mode. Refresh stale hashes without provider writes only
  when the unchanged peer confirms equivalent shared content.
- Inspect unresolved ETag holds privately in Duplicates. Existing UID holds,
  linked contact checks and one-way backups remain independent.

## v0.1.6-beta — 2026-12-30

- Keep photos separate per two-way iCloud/Google contact pair, including
  duplicate merges. Existing pairs continue to sync photos by default.
- Compare phone numbers, types, preferences and photo presence when reviewing
  a held link. Accept equivalent mobile voice labels, not different numbers.
- Require fresh previews after a photo policy change. No automatic releases.

## v0.1.5-beta — 2026-12-30

- Accept equivalent contact formats after linked updates and in merge previews.
  Report unexpected differences by field and reason without logging values.
- Review held UID links separately from duplicates. A five-minute preview and
  fresh checks allow a single local release without editing either provider.
  One-way backup holds remain in place.
- Invalidate old merge previews. Already archived jobs can still be resumed.

## v0.1.4-beta — 2026-12-30

- Avoid adding redundant email addresses and telephone numbers during a
  duplicate merge. Keep each main card’s existing spelling and formatting.
  Preserve distinct extensions, labels and opaque metadata.
- Show the actual field changes in the preview. Review a new preview after
  upgrading; the update does not edit contacts or run a cleanup.

## v0.1.3-beta — 2026-12-30

- Link explicitly confirmed iCloud and Google contact keepers with different
  UIDs. Keep each provider’s original identity across subsequent syncs. Include
  links in duplicate maintenance backups, previews and recovery checks.
- Stop sync if a linked identity is missing or ambiguous. Block destructive
  maintenance and address book reassignment while links are active.
- Attribute activity and resolved titles to the mapping that ran rather than
  guessing from a shared storage name. Thanks to @heykea for the contribution
  in [#2](https://github.com/cutzenfriend/cardAndCalSyncer/pull/2) addressing
  [#1](https://github.com/cutzenfriend/cardAndCalSyncer/issues/1).

## v0.1.2-beta — 2026-12-30

### Added

- Review duplicate contacts in linked iCloud and Google address books. Protect
  a personal card, choose keepers and review field conflicts before confirming.
  Existing copies are not removed during installation. Duplicate maintenance
  includes local backups, restore previews and mapping-specific sync holds.

- Configurable display time zone and event-aware calendar parsing. The Clear
  date filter now uses event dates instead of time zone transition dates.
- Clear requires a complete preview and explicit confirmation. Full clears also
  require the selected names. Resume unfinished work in blocks. Affected mappings
  stay paused across restarts until their sync state is safe to use.

- Per-mapping incident reminders, configurable in hours (default: six), with
  a separate recovery notice and failure count. State survives restarts.

### Fixed

- Hold suspicious contact UID replacements before syncing a delete/create loop
  between iCloud and Google. Guarded runs no longer retry as unprotected writes
  or reset the sync cache automatically when a side appears empty. This also
  includes the protection previously shipped in the separate hotfix image.
- Evaluate the DEBUG sync as a real second attempt. Report successful retries,
  combine activities and avoid duplicate failure alerts. Do not treat network
  failures immediately after an item operation as harmless skips.

- Stop cancels the active mapping, not the scheduler. Cancelled runs have an
  end time and do not clear a previous failure. Other mappings keep running;
  the stopped mapping waits until its next scheduled interval.
- Fix UIDs tracks repairs across interruptions, checks the replacement before
  removing the original, and reports unfinished scans. Resume explicitly;
  mappings with unresolved writes are held back from sync, diagnosis and Clear.

## v0.1.1-beta — 2026-12-20

### Added

- **Installs on a phone.** Added to a Home Screen, CaCs opens without browser
  chrome under its own icon. Below 680 px the five sections leave the top bar
  and become a tab bar at the bottom of the screen, within thumb reach; tables
  stack into rows instead of scrolling sideways; everything keeps clear of the
  notch and the home indicator. Staying signed in is the default once
  installed, because there is no address bar to sign in from again. Adding it
  to a Home Screen needs no certificate and works over plain `http://` on a
  LAN. A service worker caches the interface and answers an unreachable server
  in the app's own voice rather than the browser's error — browsers only allow
  one on a secure page, so it stays switched off until CaCs is served over
  HTTPS.
- **Housekeeping that runs itself.** The rolling vdirsyncer log rotates at a
  size you set, run history is capped, and the SQLite database is compacted so
  deleted history is handed back to the disk instead of sitting in the file.
  Under *Configuration → Housekeeping*, with a *Clean up* button for right now.

### Changed

- **Rejected credentials are no longer retried into a throttle.** When a server
  turns a mapping away with a 401 or 403, that mapping is held back — 15 min,
  then 1 h, then 6 h, then parked — instead of knocking on every interval. This
  matters most on iCloud: changing your Apple ID password revokes every
  app-specific password, and an hour of failed sign-ins gets the account
  throttled, after which iCloud refuses even a *corrected* password for a
  while. The dashboard says which mapping is held back and why, and anything
  you start by hand ignores the hold, so a fixed password can be tested at
  once.

### Fixed

- A failed collection discovery left nothing in the run log but "please run
  vdirsyncer discover". The 401 that actually caused it was dropped. The
  discovery output is kept now.
- A pair whose mappings were all being held back reported a successful sync,
  though nothing had run. It now reports that it was skipped.
- The debug retry that follows a failure was itself another sign-in attempt. It
  is skipped when the cause is already known to be a rejected credential.

## v0.1.0-beta — 2026-12-04

First public beta: bidirectional calendar and contact sync between iCloud,
Google, Microsoft and any CalDAV/CardDAV server, in one container with a web
interface. See the
[release notes](https://github.com/cutzenfriend/cardAndCalSyncer/releases/tag/v0.1.0-beta)
for what it covers.