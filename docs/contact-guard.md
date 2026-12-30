# Contact UID safety hold

Two-way iCloud / Google contact mappings and one-way contact mirrors with
saved holds run through `app/contact_guard.py`.
This hooks the action planner of **vdirsyncer 0.20.0** in a dedicated subprocess.
Run `PYTHONPATH=app python -m unittest discover -s tests` before upgrading it.

The guard compares old and current resource ownership before any action runs,
including updates and conflicts. A URL reused for a different UID holds both.
For changed URLs it checks normalized vCard hashes, including the unchanged
peer because the last update may leave an older target hash in vdirsyncer.
If both URL and format changed it can use a matching formatted
name **plus** the exact old UID recently created on the disappearing side
(last 1,000 titled creations in successful runs of the mapping within 24 hours).
A name alone never merges or deletes cards. A legitimate delete/recreate can also
trigger a hold. Without a prior status or matching evidence detection is not guaranteed.

The guard rolls back the proposed sync status for the affected identities and skips
their writes in both directions. Other cards continue. A successful run can have
holds: check the run log for `Contact UID guard held`. A new hold emits a warning
via configured failure notifications. Empty-side automatic status resets and the
second diagnostic write pass are disabled for guarded mappings.

Mapping-specific UID digests and provider-specific resource and content
digests are persisted under `/data/status/contact-guard/`. Existing UID-only
files remain readable and gain fingerprints as held resources are observed.
If UID, URL and content all change together, detection is not guaranteed.
They survive restarts. No existing duplicates are removed. A held card does not
propagate edits through this mapping. A duplicate merge or restore also freezes
the affected UIDs on linked one-way backup mappings, including the keeper.
This prevents the next sync from removing archived copies. Later changes to
those same UIDs will not reach the mirror either. There is no automatic expiry.
Unrelated contacts still sync. Do not clear the sync status to work around a hold.

Use **Duplicates** to review existing copies. Never remove an entire guard
file to release one contact: it can also protect unrelated cards. If the
review cannot safely reconcile a change, keep the mapping paused and retain
both address books, the operation history and the complete status folder.
Older versions may not honor these holds. Keep sync disabled during rollback.
