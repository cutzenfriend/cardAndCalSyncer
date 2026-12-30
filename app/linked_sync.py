"""Expose explicitly linked contacts to vdirsyncer 0.20 as one identity."""
from contextlib import contextmanager

from vdirsyncer.vobject import Item

from dup_cards import LOCAL, fold, parse, require_compatible
from card_compare import differences
from uid_links import read_links


def usable_etag(tag):
    # FilesystemStorage uses unquoted validators; never allow wildcard or weak DAV tags.
    return bool(tag and str(tag).strip() not in ('', '*') and not str(tag).lstrip().startswith('W/'))


def linked_item(source, target):
    # Never split a property group, or attach a source label to an unrelated
    # local property with the same (case-insensitive) group on the target.
    lines = ['BEGIN:VCARD']
    retained = set()
    cards = (parse(target.raw), parse(source.raw))
    require_compatible(cards)
    for fields, local in zip(cards, (True, False)):
        excluded = {group.casefold() for key, _, _, group in fields
                    if group and (key in LOCAL) != local}
        groups = set()
        for key, _, line, group in fields:
            if (key in LOCAL) != local:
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
    def __init__(self, storage, kind, links, pending_put):
        self.pending_put = pending_put
        self.storage = storage
        self.kind = kind
        self.updated_hashes = {}
        self.by_href = {link[kind]['href']: link for link in links}

    def __str__(self):
        return str(self.storage)

    def __getattr__(self, key):
        return getattr(self.storage, key)

    async def update(self, href, item, etag):
        link = self.by_href.get(href)
        if not link:
            return await self.storage.update(href, item, etag)
        if item.uid != link['icloud']['uid'] or not etag:
            raise ValueError('Unsafe linked contact update')
        uid = link[self.kind]['uid']
        target, fresh = await self.storage.get(href)
        if fresh != etag or not usable_etag(fresh):
            raise ValueError('Linked contact changed before update')
        check_card(target, uid)
        item = linked_item(item, target)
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
            self.updated_hashes[href] = actual.hash
        return current

    async def get_multi(self, hrefs):
        async for href, item, etag in self.storage.get_multi(hrefs):
            link = self.by_href.get(href)
            if link:
                check_card(item, link[self.kind]['uid'])
                if self.kind == 'google':
                    item = item.with_uid(link['icloud']['uid'])
            yield href, item, etag


@contextmanager
def linked_sync(engine, path, kinds, pending_put):
    links = read_links(path) if path else []
    if not links:
        yield links
        return
    original = engine._StorageInfo

    class LinkedInfo(original):
        def __init__(self, storage, status):
            kind = kinds[0 if status.get == status.parent.get_a else 1]
            wrapped = LinkedStorage(storage, kind, links, pending_put)
            super().__init__(wrapped, status)
            lookup = status.get_by_href
            # Never trust a cached logical UID for a linked resource. Make
            # prepare_new_status fetch it even when its ETag looks unchanged.
            status.get_by_href = lambda href: ((None, None) if href in wrapped.by_href
                                               else lookup(href))
            update = status.update_ident

            def record(ident, meta):
                # Update in 0.20 replaces only the ETag, leaving a stale hash.
                if meta.href in wrapped.by_href:
                    meta.hash = wrapped.updated_hashes.pop(meta.href)
                update(ident, meta)

            status.update_ident = record

        async def prepare_new_status(self):
            nonempty = await super().prepare_new_status()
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
