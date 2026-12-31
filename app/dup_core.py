"""Scoped contact deduplication. The caller serializes access with the sync runner."""
from dup_state import Journal
from dup_local import Local
from mapping_safety import linked_mappings
from dup_write import execute, restore_plan
from dup_cards import identity, plan, ME
import json
import os
from contact_guard import digest, etag_markers, load_guard
from pathlib import Path

import aiohttp
import enrich
import confgen
from dup_cards import describe, groups, require, Invalid


def resolve(cfg, pair, collection, *, reconnect=None):
    p = cfg['pairs'][pair]
    mapping, = [c for c in p['collections'] if c[0] == collection]
    accounts = [p['a'], p['b']]
    kinds = [cfg['accounts'][a]['kind'] for a in accounts]
    require(p['service'] == 'contacts' and set(kinds) == {'icloud','google'} and
            confgen.mapping_dirconf(mapping,p)[0] == 'both' and
            (not mapping[3:4] or mapping[3] in ('both',None,'')) and
            (mapping[3:4] == ['both'] or p.get('direction','both') == 'both') and
            collection not in ('.','..','') and '/' not in collection and '/' not in pair,
            'Select a two-way iCloud and Google contact mapping.')
    deltas = enrich._collection_deltas(pair)[collection]
    configs = {}
    for aid, kind, delta, expected in zip(accounts,kinds,deltas,mapping[1:3],strict=True):
        require(delta and delta.get('collection') == expected, 'Reload connected collections.')
        conf = enrich.build_collection_config(aid,cfg['accounts'][aid],'contacts',delta)
        if kind == 'google':
            require(conf['type'] == 'google_contacts' and
                    (aid == reconnect or Path(conf['token_file']).is_file()),
                    'Connect Google first.')
            os.environ.setdefault('OAUTHLIB_RELAX_TOKEN_SCOPE','1')
        else:
            require(conf['type'] == 'carddav' and delta.get('url'), 'Reload iCloud collections.')
        configs[kind] = conf
    return configs


def mapping_binding(cfg, configs, targets, payload=None):
    # Credentials may be renewed between attempts, never the books.
    public = {kind: {k: v for k, v in config.items()
                     if k not in ('password', 'client_secret')}
              for kind, config in configs.items()}
    pair = cfg['pairs'][targets[0][0]]
    fingerprint = digest(public, targets, pair['a'], pair['b'])
    current = 'v2:' + fingerprint
    if payload is None:
        return current
    saved = payload['binding']
    require(payload['targets'] == [list(t) for t in targets], 'Mapping changed.')
    if saved != current:
        # Unversioned test journals: reproduce the exact original digest.
        # Never infer a missing password or rewrite an unverifiable binding.
        require(saved in (fingerprint, digest(configs, targets)), 'Mapping changed.')
    return saved


def plan_links(members, after, links, confirm):
    keep = {c['book']: dict(uid=c['uid'], href=c['href'])
            for c in members if after[c['id']] is not None}
    affected = {c['uid'] for c in members}
    for link in links:
        if any(e['uid'] in affected for e in link.values()):
            require(link == keep, 'Cannot replace a linked contact.')
    if len({c['uid'] for c in keep.values()}) < 2 or keep in links:
        return links
    require(confirm is True, 'Confirm the link between these two cards.')
    return links + [keep]


async def inventory(books):
    rows = []
    for kind, storage in books.items():
        tags = {}
        async for href, tag in storage.list():
            require(href and href not in tags, 'Ambiguous contact resource.')
            tags[href] = tag
        hrefs = list(tags)
        uids = set()
        for i in range(0,len(hrefs),64):
            async for href,item,tag in storage.get_multi(hrefs[i:i+64]):
                require(tag == tags.pop(href) and item.uid not in uids,
                        'Address book changed or contains ambiguous UIDs.')
                uids.add(item.uid)
                rows.append(describe(kind, href, item, tag))
        require(not tags, 'Incomplete address book.')
    return rows


def check_merge_holds(members, snapshot):
    guard = set(snapshot['guard'])
    require(not any(etag_markers(guard, c['uid'], ('icloud', 'google')) for c in members),
            'Cannot merge contacts under ETag hold. Review this mapping first.')


def etag_holds(local, rows, links, policy):
    if not local.guard.exists():
        return
    from card_compare import differences
    guard = load_guard(local.guard)
    linked = {ref['uid'] for link in links for ref in link.values()}
    contacts = {}
    for row in rows:
        if row['uid'] not in linked:
            contacts.setdefault(row['uid'], {})[row['book']] = row
    for uid, cards in contacts.items():
        for kind in ('icloud', 'google'):
            if digest('etag-v1', kind, uid) not in guard:
                continue
            if len(cards) == 2:
                changes = differences(cards['icloud']['raw'], cards['google']['raw'],
                                      cross_book=True, photo_policy=policy)
            else:
                missing = 'Google' if 'icloud' in cards else 'iCloud'
                changes = [f'Missing {missing} contact.']
            card = cards.get(kind) or next(iter(cards.values()))
            yield dict(book=kind, uid=uid, label=card['label'], differences=changes)


class Service(Journal):
    def __init__(self, root: Path, db_path: str):
        self.root = root
        self.db_path = db_path

    def google_bindings(self, cfg, account):
        """Keep job identity even when several jobs hold the same mapping."""
        snapshot = {}
        with self.db() as db:
            jobs = db.execute("""SELECT token,pair,collection,payload,status FROM jobs
                                 WHERE status NOT IN ('preview','complete','recovered')""")
            for job in jobs:
                payload = json.loads(job['payload'])
                # Scope by both saved and current mappings before reading credentials.
                # An unrelated job may itself be waiting for a missing Google token.
                pids = {job['pair']}
                pids.update(pid for pid, _ in payload['targets'])
                pids.update(pid for pid, _ in linked_mappings(cfg, job['pair'], job['collection']))
                pairs = [cfg['pairs'][pid] for pid in pids]
                if not any(account in (p['a'], p['b']) for p in pairs):
                    continue
                # A mirror alone has no independently bound Google principal.
                primary = cfg['pairs'][job['pair']]
                require(account in (primary['a'], primary['b']))
                targets = self.targets(cfg, 'scan', job, reconnect=account)
                configs = resolve(cfg, *targets[0], reconnect=account)
                binding = mapping_binding(cfg, configs, targets, payload)
                google = configs['google']
                snapshot[job['token']] = (job['status'], binding, google['collection'], google['url'].rstrip('/'))
        from dup_local import active_links
        for pid, pair in cfg['pairs'].items():
            if account not in (pair.get('a'), pair.get('b')):
                continue
            for scope in active_links(cfg, pid):
                if self.blocked(*scope):  # journal already verified above
                    continue
                links = Local(cfg, scope).links(reconnect=account)
                google = resolve(cfg, *scope, reconnect=account)['google']
                snapshot[scope] = ('linked', digest(links), google['collection'], google['url'].rstrip('/'))
        return snapshot

    def targets(self, cfg, action, data, *, reconnect=None):
        try:
            if action in ('apply','restore','resume','restore_preview'):
                data = self.job(data['token'])
            scope = data['pair'], data['collection']
            resolve(cfg,*scope,reconnect=reconnect)
            p = cfg['pairs'][scope[0]]
            mapping, = [c for c in p['collections'] if c[0]==scope[1]]
            sources = {(p['a'],mapping[1]),(p['b'],mapping[2])}
            targets = [scope]
            for pid,other in cfg['pairs'].items():
                if other.get('service')!='contacts':
                    continue
                for m in other.get('collections',[]):
                    if (pid,m[0])==scope:
                        continue
                    a,b = (other['a'],m[1]) in sources, (other['b'],m[2]) in sources
                    if a or b:
                        direction = confgen.mapping_dirconf(m,other)[0]
                        require(a != b and direction==('a_to_b' if a else 'b_to_a'),
                                'Another writable mapping uses this book.')
                        targets.append((pid,m[0]))
            return targets
        except Invalid:
            raise
        except Exception:
            raise Invalid('Invalid or disconnected contact mapping.') from None

    async def call(self,cfg,action,data):
        try:
            if action in ('pin','retention'):
                return self.settings(action,data)
            if action == 'history':
                return self.history()
            from vdirsyncer.cli.utils import storage_instance_from_config
            targets = self.targets(cfg,action,data)
            scope = targets[0]
            configs = resolve(cfg,*scope)
            payload = (json.loads(self.job(data['token'])['payload'])
                       if action in ('apply','restore','resume','restore_preview') else None)
            binding = mapping_binding(cfg, configs, targets, payload)
            async with aiohttp.TCPConnector(limit_per_host=4) as connector:
                books = {k:await storage_instance_from_config(c,create=False,connector=connector)
                         for k,c in configs.items()}
                pair = cfg['pairs'][scope[0]]
                policy = pair.get('photo_policy', 'sync')
                require(policy in ('local', 'sync'), 'Unknown contact photo policy.')
                local_photos = policy == 'local'
                if payload and action in ('apply', 'resume') and 'group' in payload:
                    require(payload.get('photo_policy', 'sync') == policy,
                            'Photo policy changed. Preview again.')
                own = {identity('EMAIL',cfg['accounts'][pair[s]].get(k) or '')
                       for s in ('a','b') for k in ('username','email')}
                own.discard(None)

                async def protected_inventory(books):
                    rows = await inventory(books)
                    with self.db() as db:
                        saved = {r[0] for r in db.execute('SELECT key FROM protected')}
                    for c in rows:
                        key = digest(scope, c['book'], c['uid'])
                        fields = c['fields']
                        c['account_match'] = any(identity('EMAIL',v) in own for v in fields.get('EMAIL',[]))
                        c['unsupported'] = any(v.lower() != 'individual' for name in ('KIND','X-ADDRESSBOOKSERVER-KIND')
                                               for v in fields.get(name, []))
                        c['locked'] = c['unsupported'] or bool(ME.intersection(fields))
                        c['protected'] = key in saved or c['locked']
                    return rows

                rows = await protected_inventory(books)
                if action == 'protect':
                    c, = [c for c in rows if data['id'] == c['id']]
                    require(type(data['protected']) is bool)
                    require(not c['locked'], 'Cannot change built-in protection.')
                    key = digest(scope, c['book'], c['uid'])
                    with self.db() as db:
                        changed = db.execute('INSERT OR IGNORE INTO protected VALUES (?)' if data['protected']
                                             else 'DELETE FROM protected WHERE key=?',(key,))
                        if changed.rowcount:
                            db.execute("DELETE FROM jobs WHERE pair=? AND collection=? AND status='preview'", scope)
                    return dict(message='Protection preference saved.')
                local = Local(cfg,scope)
                if action in ('scan', 'preview'):
                    links = local.links()
                if action in ('etag_preview', 'etag_resolve'):
                    from etag_review import review
                    require(not any(self.blocked(*t) for t in targets), 'Finish duplicate maintenance first.')
                    return await review(self, local, rows, targets, binding, action, data, books)
                if action in ('release_preview', 'release'):
                    from link_review import review
                    return review(self, local, rows, targets, binding, action, data)
                if action == 'scan':
                    from link_review import held_links, missing_endpoint
                    self.prune()
                    held = [entry for entry, _ in held_links(self, local, links, rows, targets)]
                    # Show the broken link without offering incomplete merge groups.
                    incomplete = held and missing_endpoint(links, rows)
                    etags = list(etag_holds(local, rows, links, policy))
                    if etags and not incomplete and not any(self.blocked(*t) for t in targets):
                        from etag_review import options
                        choices = options(local, rows, links, policy)
                        for entry in etags:
                            entry.update(choices.get(entry['uid'], {}))
                    return dict(held_links=held, etag_holds=etags,
                                groups=[] if incomplete else [g for g,_ in groups(rows, links, local_photos=local_photos)],
                                backups=[f'{p} / {c}' for p,c in targets[1:]])
                if action == 'restore_preview':
                    return restore_plan(self,scope,data,binding,local,rows)
                if action == 'apply':
                    # execute also requires this preview snapshot to match live state.
                    check_merge_holds(payload['before'], payload['local'])
                if action in ('apply','resume','restore'):
                    return await execute(self,action,self.job(data['token']),binding,local,rows,books,protected_inventory)
                if action == 'preview':
                    for group,members in groups(rows, links, local_photos=local_photos):
                        if group['id'] == data['group']:
                            consent = data.get('confirm_protected') is True
                            confirm = data.get('confirm_link') is True
                            after = plan(group,members,data['keepers'],data['choices'],consent, confirm_link=confirm,
                                         local_photos=local_photos)
                            snapshot = local.snapshot(members)
                            check_merge_holds(members, snapshot)
                            require(snapshot.get('links', []) == links, 'Contact links changed. Scan again.')
                            updated = plan_links(members, after, links, confirm)
                            from uid_links import validate_links
                            validate_links(local.guard, updated)
                            preview = self.preview(scope,'apply',dict(group=group['id'],before=members,targets=targets,
                                confirm_protected=consent, photo_policy=policy,
                                after=after,binding=binding,local=snapshot,links_after=updated))
                            for i,c in enumerate(members):
                                if c['protected']:
                                    label = 'Protected · add fields' if after[c['id']] != c['raw'] else 'Protected · unchanged'
                                    preview['changes'][i] = label + ': ' + preview['changes'][i]
                            return preview
                    raise Invalid('Group changed. Scan again.')
                raise Invalid('Unknown action.')
        except Invalid:
            raise
        except Exception:
            raise Invalid('Contact operation failed. Check connections and retry.') from None