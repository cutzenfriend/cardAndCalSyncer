"""ETag-conditional remote operations with durable intent and read-back."""
import json
import re
import time
from vdirsyncer.vobject import Item
from vdirsyncer.exceptions import NotFoundError
from vdirsyncer.storage.dav import CardDAVStorage
from contact_guard import digest
from dup_cards import require, parse, describe, groups


MERGE_PREVIEW_VERSION = 2


def version(c):
    if c is None or c['raw'] is None:
        return None
    require(isinstance(c['etag'],str) and re.fullmatch(r'"[^"\s]+"',c['etag']),
            'A strong contact ETag is required.')
    return [c['etag'],digest(c['raw'])]


def matches(raw,actual):
    if not raw or not actual or not actual['raw']:
        return not raw and (not actual or not actual['raw'])
    def properties(text):
        return sorted(line for k,_,line,_ in parse(text) if k not in ('REV','PRODID'))
    return properties(raw)==properties(actual['raw'])


def recovery_versions(source, progress):
    # A pending intent by itself is never evidence of a write.
    known = dict(progress)
    if 'observed' in progress:
        known[progress['pending']] = progress['observed']
    elif source['after'].get(progress.get('pending')):
        # A previous keeper may be verified, but we have no safe rollback
        # version for this PUT. Reconcile it via Resume first.
        return {}
    return {c['id']:known[c['id']] for c in source['before']
            if c['id'] in known and known[c['id']] != version(c)}


def check_restore_links(payload, current):
    # Reconciliation needs each retained UID at exactly its own endpoint.
    # Project the writes by card ID so a resumed PUT is counted only once.
    links = payload.get('links_after', payload['local'].get('links', []))
    if not links:
        return
    affected = {c['uid'] for c in payload['before']} | set(payload.get('link_scope', []))
    projected = current.copy()
    for c in payload['before']:
        if payload['after'][c['id']] is not None:
            projected[c['id']] = c
        else:
            projected.pop(c['id'], None)
    locations = {}
    for c in projected.values():
        locations.setdefault(c['uid'], []).append((c['book'], c['href']))
    for link in links:
        if any(e['uid'] in affected for e in link.values()):
            for book, endpoint in link.items():
                require(locations.get(endpoint['uid']) == [(book, endpoint['href'])],
                        'Linked contact identity conflict. Restore stopped.')


def check(payload,rows,progress):
    current = {c['id']:c for c in rows}
    peers = payload.get('peers', {})
    uids = {c['uid'] for c in payload['before']} | set(payload.get('peer_uids', []))
    expected = {c['id'] for c in payload['before']} | peers.keys()
    require(all(c['id'] in expected for c in rows if c['uid'] in uids),
            'Unexpected counterpart. Contact identity changed.')
    for key, stamp in peers.items():
        require(version(current.get(key)) == stamp, 'Counterpart changed.')
    for c in payload['before']:
        key = c['id']
        actual = current.get(key)
        if actual:
            require(actual['protected'] == c['protected'], 'Contact protection changed. Preview again.')
        if c['protected']:
            target = payload['after'][key]
            require(actual and 'restore_guard' not in payload and target and
                    (target == c['raw'] or payload.get('confirm_protected') is True),
                    'Contact is protected.')
        if actual is None:
            require(not any(x['book']==c['book'] and (x['uid']==c['uid'] or x['href']==c['href'])
                            for x in rows),'Contact identity changed.')
        if key in progress:
            require(version(actual)==progress[key],'Previously verified contact changed.')
        elif key == progress.get('pending') and 'restore_guard' not in payload and payload['after'][key]:
            # A confirmed resume can adopt a manual repair, never a merely
            # equivalent vCard (matches ignores REV, PRODID and ordering).
            stamp = version(actual)
            rejected = progress.get('observed') or progress.get('rejected')
            require(stamp and (not rejected or stamp[0] != rejected[0]),
                    'Check the pending keeper in backup history before resuming.')
            if actual['raw'] == payload['after'][key]:
                require(stamp[0] != c['etag'], 'Keeper content changed without a new ETag.')
                progress[key] = stamp
                del progress['pending']
            else:
                require(not c['protected'] and actual['raw'] == c['raw'],
                        'Correct the pending keeper as described in backup history before resuming.')
                # Only this invocation uses the new If-Match; the archived
                # original remains immutable and a retry must revalidate it.
                c['etag'] = stamp[0]
            progress.pop('observed', None)
            progress.pop('rejected', None)
        elif (key==progress.get('pending') and not matches(payload['after'][key],c)
              and matches(payload['after'][key],actual)):
            progress[key] = version(actual)
            del progress['pending']
        else:
            require(version(c)==version(actual),'Original contact changed. Scan again.')
    if 'restore_guard' in payload:
        check_restore_links(payload, current)


async def verify_absent(storage, href):
    # DAV get() uses REPORT, whose missing/forbidden propstats both become
    # NotFoundError. Only a direct request can establish resource absence.
    try:
        if isinstance(storage, CardDAVStorage):
            response = await storage.session.request('GET', href, allow_redirects=False,
                headers={**storage.session.get_default_headers(), 'Cache-Control':'no-cache'})
            if response.status == 404:
                return
        else:
            await storage.get(href)
    except NotFoundError:  # DAV HTTP wrapper maps 404/410 to this exception.
        return
    require(False, 'Cannot verify contact deletion.')


async def verify_missing(payload, rows, books):
    present = {c['id'] for c in rows}
    for c in payload['before']:
        if c['id'] not in present:
            await verify_absent(books[c['book']], c['href'])


async def readback(storage,c):
    result = [describe(c['book'],h,item,tag) async for h,item,tag in storage.get_multi([c['href']])]
    require(len(result)==1 and result[0]['id']==c['id'],'Cannot verify keeper identity.')
    return result[0]


def check_saved_protection(service, scope, cards):
    # A saved UID may be protected even when absent from today's inventory.
    with service.db() as db:
        saved = {r[0] for r in db.execute('SELECT key FROM protected')}
    require(not any(digest(scope,c['book'],c['uid']) in saved for c in cards), 'Contact is protected.')


async def execute(service,action,job,binding,local,rows,books,inventory):
    payload = json.loads(job['payload'])
    token = job['token']
    require(binding==payload['binding'],'Mapping changed.')
    if job['kind']=='restore':
        check_saved_protection(service, (job['pair'],job['collection']), payload['before'])
    progress = json.loads(job['progress'])
    if action=='resume':
        require(job['status'] in ('running','failed'),'Nothing to resume.')
        service.download(token)
        await verify_missing(payload, rows, books)
        check(payload,rows,progress)
    else:
        require(job['status']=='preview' and action==job['kind'] and 0<=time.time()-job['created']<900
                and (action!='apply' or payload.get('preview_version') == MERGE_PREVIEW_VERSION),
                'Preview expired or already used.')
        check(payload,rows,progress)
        if action=='apply':
            current = groups(rows, local.links(), local_photos=payload.get('photo_policy') == 'local')
            require(any(g['id'] == payload['group'] for g, _ in current), 'Duplicate group changed.')
        else:
            await verify_missing(payload, rows, books)
            if 'recovery' in payload:
                service.download(payload['recovery'])
        scope = payload['before'] + [{'uid': uid} for uid in payload.get('link_scope', [])]
        require(local.snapshot(scope)==payload['local'],'Sync state changed. Preview again.')
        service.archive(job,payload)
    try:
        after = payload['after']
        keepers = [c for c in payload['before'] if after[c['id']] is not None]
        async def verify_keepers():
            for main in keepers:
                if main['id'] in progress:
                    actual = await readback(books[main['book']],main)
                    require(version(actual)==progress[main['id']], 'Keeper changed before write.')

        for c in keepers:
            key = c['id']
            if key in progress:
                continue
            storage = books[c['book']]
            raw = after[key]
            acknowledged = None
            unchanged = matches(raw,c)
            if not unchanged:
                if action == 'resume':
                    await verify_keepers()
                    if c['raw'] is not None:
                        require(version(await readback(storage,c)) == version(c), 'Keeper changed before retry.')
                progress['pending'] = key
                service.record(token,progress)
            if c['raw'] is None:
                # Pinned DAV adapter issues If-None-Match: * only with etag=None.
                href,acknowledged = await storage._put(c['href'],Item(raw),None)
                require(href==c['href'],'Provider changed restore location.')
            elif not unchanged:
                acknowledged = await storage.update(c['href'],Item(raw),c['etag'])
            actual = await readback(storage,c)
            require(not unchanged or version(actual)==version(c), 'Keeper changed during verification.')
            require(not acknowledged or acknowledged == actual['etag'], 'Keeper changed after write.')
            accepted = matches(raw,actual)
            if job['kind']=='apply' and not accepted:
                # Without an acknowledgement the readback can rule out a
                # stale retry, but must never authorize a rollback write.
                trusted = acknowledged and acknowledged != c['etag']
                progress['observed' if trusted else 'rejected'] = version(actual)
            require(accepted,'Provider changed the merged card. No further deletions.')
            progress[key] = version(actual)
            progress.pop('pending', None)
            service.record(token,progress)
        for c in payload['before']:
            key = c['id']
            if key in progress:
                continue
            await verify_keepers()
            progress['pending'] = key
            service.record(token,progress)
            await books[c['book']].delete(c['href'],c['etag'])
            await verify_absent(books[c['book']], c['href'])
            progress[key] = None
            del progress['pending']
            service.record(token,progress)
        final = await inventory(books)
        await verify_missing(payload, final, books)
        check(payload,final,progress)
        local.reconcile(payload,final)
        service.record(token,progress,'complete')
        return dict(message='Contacts and mapping state verified.')
    except BaseException:
        service.record(token,progress,'failed')
        raise

def restore_plan(service,scope,data,binding,local,rows):
    job = service.job(data['token'])
    partial = job['status']=='failed'
    require(job['kind']=='apply' and (partial or job['status']=='complete'),'Choose a merge backup.')
    service.download(job['token'])
    source = json.loads(job['payload'])
    require(source['binding']==binding,'Original mapping changed.')
    progress = json.loads(job['progress'])
    ids = data.get('ids')
    originals = {c['id']:c for c in source['before']}
    require(isinstance(ids,list) and set(ids)<=originals.keys(),'Unknown backup card.')
    chosen = set(ids) or set(originals)
    if partial:
        changes = recovery_versions(source, progress)
        require(not ids and changes, 'Recover all affected contacts together.')
        chosen = set(changes)
        progress = {key:changes.get(key, version(c)) for key,c in originals.items()}
        require(local.snapshot(source['before']) == source['local'], 'Mapping state changed during merge.')
    current = {c['id']:c for c in rows}
    before,after = [],{}
    for key in sorted(chosen):
        c = originals[key]
        actual = current.get(key)
        require(not c['protected'] and not (actual and actual['protected']), 'Contact is protected.')
        require(version(actual)==progress[key], 'Contact edited since merge. Restore stopped.')
        before.append(actual or dict(c,raw=None,fields={},etag=None))
        after[key] = c['raw']
    uids = {c['uid'] for c in before}
    check_saved_protection(service, scope, before)
    # Undo the link only when restoring its endpoints (or a displaced
    # counterpart). A selective restore of unrelated copies keeps it intact.
    links = local.links()
    previous = source['local'].get('links', [])
    expected = previous if partial else source.get('links_after', previous)
    related = [link for link in expected if any(x['uid'] in uids for x in link.values())]
    for link in related:
        uids.update(x['uid'] for x in link.values())
    require([link for link in links if any(e['uid'] in uids for e in link.values())] == related,
            'Contact links changed since merge.')
    desired = [link for link in links if link not in related or link in previous]
    extra = sorted(uids - {c['uid'] for c in before})
    peers = {key:progress[key] for key,c in originals.items() if key not in chosen and (partial or c['uid'] in uids)}
    plan = dict(targets=source['targets'],group=source['group'],binding=binding,before=before,after=after,peers=peers,
                local=local.snapshot(before + [{'uid':uid} for uid in extra]),restore_guard=source['local']['guard'],
                links_after=desired, link_scope=extra, peer_uids=extra)
    if partial:
        plan.update(recovery=job['token'], recovery_progress=digest(job['progress']),
                    peer_uids=[originals[key]['uid'] for key in peers])
    check(plan,rows,{})
    return service.preview(scope,'restore',plan)