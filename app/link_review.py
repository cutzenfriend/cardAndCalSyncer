"""Local-only review of interrupted linked contact updates."""
from contextlib import closing
from collections import Counter
import secrets
import time

from contact_guard import digest, load_guard
from dup_cards import Invalid, require
from dup_write import version
from vdirsyncer.vobject import Item


def missing_endpoint(links, rows):
    present = {(c['book'], c['href'], c['uid']) for c in rows}
    return any((book, ref['href'], ref['uid']) not in present
               for link in links for book, ref in link.items())


def held_links(service, local, links, rows, targets):
    if not links or not local.guard.exists():
        return
    policy = local.pairs[local.scope[0]].get('photo_policy', 'sync')
    require(policy in ('sync', 'local'), 'Unknown contact photo policy.')
    guard = load_guard(local.guard)
    with closing(local.connect()) as db:
        status = local.review_status(db)
    blocked = any(service.blocked(*scope) for scope in targets)
    incomplete = missing_endpoint(links, rows)
    counts = Counter(c['uid'] for c in rows)
    cards = {(c['book'], c['href']): c for c in rows}
    for link in links:
        keys = {digest(ref['uid']) for ref in link.values()}
        keys.update(digest(kind, 'href', ref['href']) for kind, ref in link.items())
        if not keys & guard:
            continue
        apple, google = link['icloud'], link['google']
        label = cards.get(('icloud', apple['href']), {}).get('label', 'Unnamed contact')
        problems = [] if keys <= guard else ['Incomplete linked update hold.']
        if incomplete:
            problems.append('Missing linked contact.')
        if blocked:
            problems.append('Resume the unfinished operation first.')
        from card_compare import differences, contact_details
        details = None
        endpoints = [cards.get((kind, link[kind]['href'])) for kind in local.kinds]
        old = status.get(apple['uid'])
        if not old or google['uid'] in status or old[1:3] != tuple(link[k]['href'] for k in local.kinds):
            problems.append('Missing or ambiguous planner identity.')
        if all(c and c['uid'] == link[k]['uid'] and counts[c['uid']] == 1
               for k, c in zip(local.kinds, endpoints)):
            for i, c in enumerate(endpoints):
                try:
                    version(c)
                except Invalid as exc:
                    problems.append(str(exc))
                if old and old[5+i] == c['etag'] and old[3+i] != Item(c['raw']).hash:
                    problems.append('Content changed without a new ETag.')
            raw = {c['book']: c['raw'] for c in endpoints}
            details = contact_details(raw['icloud'], raw['google'], policy)
            problems.extend(differences(raw['icloud'], raw['google'], cross_book=True,
                                        photo_policy=policy))
        elif not incomplete:
            problems.append('Ambiguous linked contact.')
        # The guard filename binds the account/collection mapping. Keep incomplete
        # or weak-ETag endpoints visible for review even when release is disabled.
        versions = [(c['book'], c['href'], c['uid'], c['etag'], c['raw']) if c else None
                    for c in endpoints]
        entry = dict(id=digest(local.scope, local.guard.name, link, versions, policy), details=details,
                   label=label, icloud_uid=apple['uid'],
                   google_uid=google['uid'], differences=problems, can_release=not problems)
        yield entry, (keys, guard, endpoints, status)


def review(service, local, rows, targets, binding, action, data):
    links = local.links()
    for entry, state in held_links(service, local, links, rows, targets):
        if entry['id'] == data['id']:
            break
    else:
        raise Invalid('Linked contact hold changed or missing. Scan again.')
    require(entry['can_release'], 'Linked contacts require further review.')
    keys, guard, endpoints, status = state
    # A new pending PUT can recreate precisely the same four guard keys.
    revision = local.guard_revision()
    fingerprint = digest(binding, links, entry['id'], sorted(guard), status,
                         revision,
                         [version(c) for c in endpoints])
    with service.db() as db:
        db.execute('CREATE TABLE IF NOT EXISTS link_previews('
                   'token TEXT PRIMARY KEY, created REAL, fingerprint TEXT)')
        now = time.time()
        db.execute('DELETE FROM link_previews WHERE created <= ?', (now - 300,))
        if action == 'release':
            require(data.get('confirm') is True, 'Explicit confirmation required.')
            used = db.execute('DELETE FROM link_previews WHERE token=? AND fingerprint=? AND created<=?',
                              (data['token'], fingerprint, now))
            if used.rowcount == 1:
                db.execute('DELETE FROM link_previews WHERE fingerprint=?', (fingerprint,))
        else:
            token = secrets.token_hex(32)
            db.execute('INSERT INTO link_previews VALUES (?,?,?)', (token, now, fingerprint))
    if action == 'release':
        require(used.rowcount == 1, 'Review changed or expired. Scan again.')
        local.release_link(entry['icloud_uid'], endpoints, status, links, guard, keys, revision)
        return dict(summary='Linked contact released locally. No provider changes.')
    notice = (['Keep photos separate. Photo differences do not block this release.']
              if local.pairs[local.scope[0]].get('photo_policy') == 'local' else [])
    return dict(token=token, summary='Release locally only. Preview valid for five minutes.',
                changes=notice + [f"Refresh local sync status for {c['book']} UID {c['uid']}" for c in endpoints]
                        + ['Remove this link’s update hold. No contacts or mirrors will be written.'])