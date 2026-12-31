"""Coordinate duplicate maintenance with the single-process sync runner."""
import asyncio
import logging
import re
from pathlib import Path

import alerts
import clear_journal
import repair_journal

WRITES = {"apply", "resume", "restore"}
ETAG_REVIEW = {"etag_preview", "etag_resolve"}
REVIEWS = ETAG_REVIEW | {"release_preview", "release"}
LOCAL = {"history", "retention", "pin"}
log = logging.getLogger("cacs.duplicates")


def validate(cfg, action, data):
    if action in REVIEWS:
        fields = {"pair", "collection", "id"}
        if action in ETAG_REVIEW:
            if data.get("mode") not in ("winner", "accept"):
                raise ValueError("Select a resolution mode")
            fields.add("mode")
            if action == "etag_resolve" and data.get("confirm_legacy") is True:
                fields.add("confirm_legacy")
        if action in ("release", "etag_resolve"):
            if data.get("confirm") is not True:
                raise ValueError("Confirm a valid preview first")
            fields.update(("token", "confirm"))
        if set(data) != fields:
            raise ValueError("Select one held contact")
        for key in fields & {"id", "token"}:
            if not isinstance(data[key], str) or not re.fullmatch(r"[0-9a-f]{64}", data[key]):
                raise ValueError("Invalid UID link or preview reference")
    if action in WRITES | {"pin", "restore_preview"}:
        token = data.get("token")
        if not isinstance(token, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", token):
            raise ValueError("Invalid operation reference")
    if action == "restore_preview":
        ids = data.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) and i for i in ids):
            raise ValueError("Select cards to restore or explicitly choose the entire backup")
    if action in {"pin", "protect"}:
        key = "pinned" if action == "pin" else "protected"
        if type(data.get(key)) is not bool:
            raise ValueError("Choose a protection setting")
    if action == "retention" and (type(data.get("days")) is not int or data["days"] < 1):
        raise ValueError("Choose a positive retention period in whole days")
    if action in {"scan", "preview", "protect"} | REVIEWS:
        for name in (data.get("pair"), data.get("collection")):
            if (not isinstance(name, str) or not name.strip() or name in (".", "..")
                    or any(c in name for c in "/\\\x00")):
                raise ValueError("Invalid address book")
        if cfg["pairs"].get(data["pair"], {}).get("service") != "contacts":
            raise ValueError("Choose a contact mapping")


class Maintenance:
    def __init__(self, runner):
        self.runner = runner
        self.service = None
        self.active = set()
        self.serial = asyncio.Lock()

    def backend(self):
        if self.service is None:
            from dup_core import Service
            path = self.runner.db.path
            self.service = Service(Path(path).parent / "backups" / "duplicates", path)
        return self.service

    def blocked(self, pair, short=None):
        if any(p == pair and (short is None or c == short) for p, c in self.active):
            return True
        if self.service is None and not (Path(self.runner.db.path).parent / "backups" / "duplicates").exists():
            return False
        return self.backend().blocked(pair, short)

    def holds(self):
        held = set(self.active)
        if self.service is not None or (Path(self.runner.db.path).parent / "backups" / "duplicates").exists():
            held.update((row["pair"], row["collection"]) for row in self.backend().holds())
        return sorted(held)

    async def verify_google(self, account, acc, token):
        """Prove the newly authorized account still resolves the held book."""
        import json
        import tempfile
        import aiohttp
        from vdirsyncer.storage.google import GoogleContactsStorage

        try:
            if self.active:
                raise ValueError()
            if self.service is None and not (Path(self.runner.db.path).parent / 'backups' / 'duplicates').exists():
                from dup_local import active_links
                cfg = self.runner.store.get()
                if any(any(active_links(cfg, pid)) for pid, pair in cfg['pairs'].items()
                       if account in (pair.get('a'), pair.get('b'))):
                    raise ValueError('Missing duplicate journal for linked contacts')
                return
            service = self.backend()
            snapshot = service.google_bindings(self.runner.store.get(), account)
            required = {(collection, url) for _, _, collection, url in snapshot.values()}
            for _, url in required:
                if not re.fullmatch(r'https://www\.googleapis\.com/carddav/v1/principals/[^/]+/lists/[^/]+', url):
                    raise ValueError()
            if not required:
                return
            with tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / 'candidate.token'
                path.write_text(json.dumps(token))
                async with aiohttp.TCPConnector() as connector, asyncio.timeout(30):
                    found = {(item['collection'], item['url'].rstrip('/')) async for item in
                             GoogleContactsStorage.discover(token_file=str(path), connector=connector,
                                 client_id=acc['client_id'], client_secret=acc['client_secret'])}
            # The caller holds serial until the synchronous token replacement.
            if (not required <= found or self.active or
                    snapshot != service.google_bindings(self.runner.store.get(), account)):
                raise ValueError()
        except Exception:
            raise ValueError('Cannot verify the original Google address book. Reconnect the same account.') from None

    def check_config(self, pid=None, account=None, contacts=False, credentials_only=False):
        from fastapi import HTTPException
        for key, pair in self.runner.store.get()["pairs"].items():
            if contacts or key == pid or account in (pair.get("a"), pair.get("b")):
                if any(p == key for p, _ in self.active) or (not credentials_only and self.blocked(key)):
                    raise HTTPException(409, "Finish duplicate maintenance before changing this connection")

    async def run(self, action, data):
        if action in WRITES and (data.get("confirm") is not True or not data.get("token")):
            raise ValueError("Confirm a valid preview first")
        if self.serial.locked():
            raise ValueError("Duplicate maintenance is busy")
        async with self.serial:
            service = self.backend()
            job = self.runner
            cfg = job.store.get()
            validate(cfg, action, data)
            if action in LOCAL:
                return await service.call(cfg, action, data)
            # No await between checking the runner lock and publishing the
            # reservations. Subsequent scheduler entries see them inside _lock.
            if job._lock.locked():
                raise ValueError("Another operation is running. Try again when it finishes.")
            targets = set(service.targets(cfg, action, data))
            if not targets:
                raise ValueError("No linked contact mappings")
            for pair, short in targets:
                if action in REVIEWS and service.blocked(pair, short):
                    raise ValueError("Finish duplicate maintenance first")
                if (job.linked_hold(pair, short)
                        or clear_journal.blocked(job.db.path, pair, short)
                        or repair_journal.unfinished(job.db.path, pair, short)):
                    raise ValueError("Finish Clear or UID repair first")
            self.active = targets
            complete = False
            try:
                result = await service.call(cfg, action, data)
                complete = not any(service.blocked(p, c) for p, c in targets) if action in WRITES else False
                return result
            finally:
                self.active = set()
                if action in WRITES:
                    await self._report(cfg, action, complete)

    async def _report(self, cfg, action, complete):
        prefs = cfg.get("alerts", {})
        urls = prefs.get("apprise_urls")
        if not urls or (not complete and not prefs.get("on_failure", True)):
            return
        detail = "Completed." if complete else "Not complete. Review the backup and operation history."
        try:
            await asyncio.to_thread(alerts.notify, urls, "CaCs: contact duplicates",
                                    f"{action}: {detail}", kind="success" if complete else "failure")
        except Exception:
            log.warning("Could not send duplicate maintenance notification")
