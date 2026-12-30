"""Expose explicitly linked contacts to vdirsyncer 0.20 as one identity."""
from contextlib import contextmanager

from vdirsyncer.vobject import Item

from dup_cards import LOCAL, fold, parse, require_compatible
from card_compare import differences
from uid_links import read_links


def usable_etag(tag):
    # FilesystemStorage uses unquoted validators; never allow wildcard or weak DAV tags.
    return bool(tag and str(tag).strip() not in ('', '*') and not str(tag).lstrip().startswith('W/'))


def without_photo(item):
    fields = parse(item.raw)
    photos = {g.casefold() for k, _, _, g in fields if g and k == 'PHOTO'}
    if any(g and g.casefold() in photos and k != 'PHOTO' for k, _, _, g in fields):
        raise ValueError('Ambiguous contact photo group')
    lines = [fold(line) for key, _, line, _ in fields if key != 'PHOTO']
    return Item('\r\n'.join(['BEGIN:VCARD', *lines, 'END:VCARD', '']))


def linked_item(source, target, local_photo=False):
    keep = LOCAL | {'PHOTO'} if local_photo else LOCAL
    # Never split a property group, or attach a source label to an unrelated
    # local property with the same (case-insensitive) group on the target.
    lines = ['BEGIN:VCARD']
    retained = set()
    cards = (parse(target.raw), parse(source.raw))
    require_compatible(cards)
    for fields, local in zip(cards, (True, False)):
        excluded = {group.casefold() for key, _, _, group in fields
                    if group and (key in keep) != local}
        groups = set()
        for key, _, line, group in fields:
            if (key in keep) != local:
                continue
            if group:
                groups.add(group.casefold())
            lines.append(fold(line))
        if groups & (excluded | retained):
            raise ValueError('Ambiguous linked contact property group')
        retained.update(groups)
    return Item('\r\n'.join(lines + ['END:VCARD', '']))


def check_card(item, uid):
    # Item.uid alone accepts the first of several UID properties.
    card = item.parsed
    if not card or card.name != 'VCARD' or card.subcomponents or item.uid != uid:
        raise ValueError('Linked contact UID changed or invalid card')
    fields = (line.split(':', 1)[0].split(';', 1)[0] for line in card.props)
    if sum(field.upper().split('.')[-1] == 'UID' for field in fields) != 1:
        raise ValueError('Ambiguous linked contact UID')


class LinkedStorage:
    def __init__(self, storage, kind, links, pending_put, db=None):
        self.db = db
        self.local = db is not None
        self.pending_put = pending_put
        self.storage = storage
        self.kind = kind
        self.updated_hashes = {}
        self.by_href = {link[kind]['href']: link for link in links}

    def __str__(self):
        return str(self.storage)

    def __getattr__(self, key):
        return getattr(self.storage, key)

    def remember(self, item):
        check_card(item, item.uid)
        self.db.execute('INSERT OR IGNORE INTO photo_projection VALUES (?, ?)',
                        (item.hash, without_photo(item).hash))

    async def update(self, href, item, etag):
        link = self.by_href.get(href)
        if not link and not self.local:
            return await self.storage.update(href, item, etag)
        if not link:
            link = {self.kind: dict(uid=item.uid, href=href)}
        elif item.uid != link['icloud']['uid'] or not etag:
            raise ValueError('Unsafe linked contact update')
        uid = link[self.kind]['uid']
        target, fresh = await self.storage.get(href)
        if fresh != etag or not usable_etag(fresh):
            raise ValueError('Linked contact changed before update')
        check_card(target, uid)
        item = linked_item(item, target, self.local)
        check_card(item, uid)
        with self.pending_put(link):
            written = await self.storage.update(href, item, etag)
            actual, current = await self.storage.get(href)
            check_card(actual, uid)
            if not usable_etag(current) or (written and current != written):
                raise ValueError('Linked contact changed after update')
            issues = differences(item.raw, actual.raw)
            if issues:
                # Only field names and fixed reasons may reach logs and notifications.
                raise ValueError('Linked contact fields changed after update; held for review: '
                                 + '; '.join(issues[:6]))
            if self.local:
                self.remember(actual)
            self.updated_hashes[href] = actual.hash
        return current

    async def get_multi(self, hrefs):
        async for href, item, etag in self.storage.get_multi(hrefs):
            link = self.by_href.get(href)
            if link:
                check_card(item, link[self.kind]['uid'])
                if self.kind == 'google':
                    item = item.with_uid(link['icloud']['uid'])
            if self.local:
                self.remember(item)
            yield href, item, etag


@contextmanager
def linked_sync(engine, path, kinds, pending_put, local=False):
    links = read_links(path) if path else []
    if not links and not local:
        yield links
        return
    original = engine._StorageInfo

    class LinkedInfo(original):
        def __init__(self, storage, status):
            kind = kinds[0 if status.get == status.parent.get_a else 1]
            wrapped = LinkedStorage(storage, kind, links, pending_put, status.parent._c if local else None)
            super().__init__(wrapped, status)
            if local:
                # Preserve native full hashes for UID guards, repairs and a
                # later switch to sync. Cache only fingerprints, in the same
                # transaction as vdirsyncer's status, never the pictures.
                db = status.parent._c
                db.execute('CREATE TABLE IF NOT EXISTS photo_projection '
                           '(full_hash TEXT PRIMARY KEY, shared_hash TEXT NOT NULL)')

                if status.get == status.parent.get_a:
                    db.execute('DELETE FROM photo_projection WHERE full_hash NOT IN '
                               '(SELECT hash_a FROM status UNION SELECT hash_b FROM status)')
            lookup = status.get_by_href
            # Never trust a cached logical UID for a linked resource. Make
            # prepare_new_status fetch it even when its ETag looks unchanged.
            status.get_by_href = lambda href: ((None, None) if local or href in wrapped.by_href
                                               else lookup(href))
            update = status.update_ident

            def record(ident, meta):
                # Update in 0.20 replaces only the ETag, leaving a stale hash.
                if meta.href in wrapped.updated_hashes:
                    meta.hash = wrapped.updated_hashes.pop(meta.href)
                update(ident, meta)

            status.update_ident = record

        def projection(self, value):
            row = self.status.parent._c.execute(
                'SELECT shared_hash FROM photo_projection WHERE full_hash=?', (value,)).fetchone()
            return row[0] if row else None

        def shared_hash(self, value):
            return self.projection(value) or value

        def is_changed(self, ident):
            changed = super().is_changed(ident)
            if not local or not changed:
                return changed
            old = self.status.get(ident)
            new = self.status.get_new(ident)
            return not old or self.shared_hash(old.hash) != self.shared_hash(new.hash)

        async def prepare_new_status(self):
            nonempty = await super().prepare_new_status()
            if local:
                for ident, item in self._item_cache.items():
                    new = self.status.get_new(ident)
                    if not item.uid or not usable_etag(new.etag):
                        raise ValueError('Missing contact UID or invalid ETag')
            for href, link in self.storage.by_href.items():
                ident = link['icloud']['uid']
                reserved = link['google']['uid']
                old, new = self.status.get(ident), self.status.get_new(ident)
                if (not old or not new or old.href != href or new.href != href
                        or not new.etag or self.status.get(reserved) or self.status.get_new(reserved)):
                    raise ValueError('Missing or ambiguous linked contact; review sync state')
                if old.etag == new.etag and old.hash != new.hash:
                    raise ValueError('Linked contact changed without a new ETag')
            return nonempty

    engine._StorageInfo = LinkedInfo
    try:
        yield links
    finally:
        engine._StorageInfo = original
