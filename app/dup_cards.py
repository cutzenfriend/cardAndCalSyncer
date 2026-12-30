"""Conservative vCard processing: keep original logical content lines."""
from collections import defaultdict, Counter
import re

from contact_guard import digest


class Invalid(ValueError):
    """Only constant, public error messages."""


def require(ok, message='Invalid duplicate request.'):
    if not ok:
        raise Invalid(message)


def parse(raw):
    lines = re.sub(r'\r?\n[ \t]', '', raw).splitlines()
    require(lines and lines[0].upper() == 'BEGIN:VCARD' and lines[-1].upper() == 'END:VCARD',
            'Unsupported contact format.')
    result = []
    for line in lines[1:-1]:
        match = re.fullmatch(r'(?:(\w[\w-]*)\.)?([\w-]+)((?:;(?:(?:"[^"]*")|[^:"])+)?):(.*)', line)
        require(match, 'Unsupported contact property.')
        group, key, params, value = match.groups()
        require(key.upper() not in ('BEGIN', 'END') and 'QUOTED-PRINTABLE' not in params.upper(),
                'Unsupported contact encoding.')
        result.append((key.upper(), value, line, group))
    return result


def identity(key, value):
    value = value.strip().casefold()
    if key == 'EMAIL':
        value = value.removeprefix('mailto:')
        if re.fullmatch(r'[^@\s]+@[^@\s]+', value):
            return key, value
    if key == 'TEL':
        value = re.sub(r'[\s().-]', '', value.removeprefix('tel:'))
        value = re.sub('^00', '+', value)
        if re.fullmatch(r'\+?[0-9]{7,15}', value):
            return key, value


def describe(book, href, item, tag):
    fields = defaultdict(list)
    for key, value, _, _ in parse(item.raw):
        fields[key].append(value)
    require(item.uid and fields['UID'] == [item.uid], 'Missing or ambiguous contact UID.')
    return dict(book=book, href=href, raw=item.raw, etag=tag, uid=item.uid,
                id=digest(book, href, item.uid), fields=dict(fields),
                label=next(iter(fields.get('FN', [])), 'Unnamed contact'), protected=False)


def groups(rows, links=(), *, local_photos=False):
    parents = {}
    def root(uid):
        while uid != parents[uid]:
            parents[uid] = parents[parents[uid]]
            uid = parents[uid]
        return uid

    seen = {}
    for c in rows:
        uid = c['uid']
        parents.setdefault(uid, uid)
        for k in ('EMAIL', 'TEL'):
            for v in c['fields'].get(k, []):
                if key := identity(k, v):
                    parents[root(uid)] = root(seen.setdefault(key, uid))
    # Include both endpoints even when only one still matches a copy.
    inventory = {(c['book'], c['uid'], c['href']): c['id'] for c in rows}
    endpoints = set()
    for link in links:
        for book in ('icloud', 'google'):
            ref = link[book]
            key = inventory.get((book, ref['uid'], ref['href']))
            require(key and key not in endpoints, 'Missing or ambiguous linked contact.')
            endpoints.add(key)
        parents[root(link['icloud']['uid'])] = root(link['google']['uid'])
    components = defaultdict(list)
    for c in rows:
        components[root(c['uid'])].append(c)
    for members in components.values():
        counts = Counter(c['uid'] for c in members)
        linked = [c for c in members if c['id'] in endpoints]
        if len(counts) < 2 or len(linked) == len(members) == 2:
            continue
        members.sort(key=lambda c: (c['book'] != 'icloud', -counts[c['uid']], -len(c['fields']), c['id']))
        common = set.intersection(*({ident for k in ('EMAIL','TEL') for v in c['fields'].get(k, [])
                                     if (ident := identity(k,v))} for c in members))
        kinds = {key for key, _ in common}
        confidence = ('High · shared email and phone' if len(kinds)==2 else
                      'Medium · shared email' if 'EMAIL' in kinds else
                      'Low · shared phone' if kinds else 'Blocked · indirect match only')
        protected = [c for c in members if c['protected']]
        books = defaultdict(set)
        for c in members:
            books[c['book']].add(c['uid'])
        eligible = set.intersection(*books.values())
        for c in protected:
            eligible.intersection_update({c['uid']})
        primary = next((c['uid'] for c in members if c['uid'] in eligible), None)
        blocked_reason = 'Multiple existing links in this group. Merge blocked.' if len(linked) > 2 else ''
        suggested = {c['book']: c['id'] for c in linked}
        for c in protected + members:
            if c['uid'] == primary:
                suggested.setdefault(c['book'], c['id'])
        public = []
        for c in members:
            view = {k:c[k] for k in ('book','id','label','fields','protected','locked','unsupported','account_match')}
            view['fields'] = {k:[display(k,v) for v in vals] for k,vals in c['fields'].items()}
            view['linked'] = c['id'] in endpoints
            view['recommended'] = not blocked_reason and c['id'] == suggested.get(c['book'])
            public.append(view)
        group_id = digest(sorted((c['id'], c['etag'], c['raw'], c['account_match']) for c in members))
        if linked:
            group_id = digest(group_id, sorted(c['id'] for c in linked))
        choices = conflicts(members)
        if local_photos:
            group_id = digest(group_id, 'local photos')
            choices.pop('PHOTO', None)
        yield dict(id=group_id,
                   cards=public, label=members[0]['label'], confidence=confidence,
                   blocked_reason=blocked_reason, indirect=not common, conflicts=choices), members

ME = {'X-ABME','X-AB-ME','X-APPLE-ME','X-ME','X-IS-ME','X-SELF',
      'X-ADDRESSBOOKSERVER-ME','X-ADDRESSBOOKSERVER-ME-CARD'}
LOCAL = {'VERSION','UID','PRODID','REV','CLIENTPIDMAP','SOURCE'} | ME
SINGLE = {'N','FN','BDAY','ANNIVERSARY','ORG','TITLE','ROLE','NOTE','GENDER','NICKNAME',
          'PHOTO','LOGO','SOUND','KIND','X-PHONETIC-FIRST-NAME','X-PHONETIC-LAST-NAME'}


def pid_context(fields):
    # The second component of a PID is a card-local CLIENTPIDMAP index.
    mappings, references, seen = {}, set(), set()
    for key, value, line, _ in fields:
        if key == 'CLIENTPIDMAP':
            index, _, uri = value.partition(';')
            require(re.fullmatch(r'[0-9]+', index) and re.fullmatch(r'[A-Za-z][A-Za-z0-9+.-]*:\S+', uri),
                    'Invalid CLIENTPIDMAP.')
            index = index.lstrip('0') or '0'
            require(index not in mappings, 'Ambiguous CLIENTPIDMAP.')
            mappings[index] = uri
        # Only split unquoted parameter separators, never the property value.
        header = line[:-(len(value) + 1)]
        params = re.findall(r';((?:[^;"]|"[^"]*")*)', header)
        pids = [p.partition('=')[2] for p in params if p.partition('=')[0].strip().upper() == 'PID']
        if not pids:
            continue
        require(len(pids) == 1 and key != 'CLIENTPIDMAP', 'Ambiguous PID parameter.')
        for pid in pids[0].split(','):
            match = re.fullmatch(r'([0-9]+)\.([0-9]+)', pid)
            require(match, 'Missing or invalid PID reference.')
            local, index = (number.lstrip('0') or '0' for number in match.groups())
            require((key, local, index) not in seen, 'Ambiguous PID reference.')
            seen.add((key, local, index))
            references.add(index)
    require(len(set(mappings.values())) == len(mappings), 'Ambiguous CLIENTPIDMAP URI.')
    return mappings, references


def require_compatible(cards):
    # Local metadata stays with each keeper; transferred lines are not converted.
    versions = set()
    for fields in cards:
        version = [line.upper() for key, _, line, _ in fields if key == 'VERSION']
        require(version in (['VERSION:3.0'], ['VERSION:4.0']), 'Missing or ambiguous vCard VERSION.')
        versions.add(version[0])
    require(len(versions) == 1, 'Incompatible vCard VERSION.')
    contexts = [pid_context(fields) for fields in cards]
    for index in set().union(*(refs for _, refs in contexts)):
        uris = {mapping.get(index) for mapping, _ in contexts}
        require('VERSION:4.0' in versions and None not in uris and len(uris) == 1,
                'Missing or incompatible CLIENTPIDMAP for PID.')


def display(key, value):
    if key in {'PHOTO','LOGO','SOUND','KEY'} or len(value) > 1024:
        return f'{key} [{digest(value)[:20]}]'
    return value


def choice_key(field, version):
    from card_compare import field_key
    # A grouped single may have companion labels; do not detach it from them.
    return field[2] if field[3] else field_key(field, version)


def property_options(members):
    options = defaultdict(dict)
    for c in members:
        version = next(iter(c['fields'].get('VERSION', [])), '')
        for field in parse(c['raw']):
            key, value, line, _ = field
            if key in SINGLE and value.strip(' ;'):
                # Preserve simple choices, but include parameters and group names when present.
                label = display(key, value if line == key + ':' + value else line)
                options[key].setdefault(choice_key(field, version), label)
    for key, lines in options.items():
        if len(lines) < 2:
            continue
        # A literal value may itself look like a parameterized line or a shortened label.
        if len(set(lines.values())) != len(lines):
            lines = {line: f'{i}. {label}' for i, (line, label) in enumerate(lines.items(), 1)}
        yield key, {label: line for line, label in lines.items()}


def conflicts(members):
    return {key: list(options) for key, options in property_options(members)}


def fold(line):
    # The continuation space counts towards the 75-octet vCard line limit.
    raw = line.encode()
    start = 0
    parts = []
    while start < len(raw):
        end = min(start+(74 if parts else 75),len(raw))
        while end < len(raw) and raw[end] & 0xc0 == 0x80:
            end -= 1
        parts.append(raw[start:end].decode())
        start = end
    return '\r\n '.join(parts)


def endpoint(line, version):
    """Compare only plain contact fields. Opaque parameters stay byte-exact."""
    header, _, value = line.partition(':')
    if not header.isascii():  # Unicode uppercasing can collapse distinct type tokens.
        return None
    name, *params = header.upper().split(';')
    if name not in ('EMAIL', 'TEL'):
        return None
    types = set()
    for param in params:
        if param == 'VALUE=URI' and name == 'TEL' and value.lower().startswith('tel:'):
            continue
        if param == 'VALUE=TEXT':
            continue
        match = re.fullmatch(r'TYPE=("?)([A-Z0-9-]+(?:,[A-Z0-9-]+)*)\1', param)
        if not match:
            return None
        types.update(match[2].split(','))
    if name == 'TEL':
        # RFC 2426 §3.3.1: only vCard 3.0 implies VOICE when TYPE is absent.
        if not types and version == '3.0':
            types.add('VOICE')
        # Only visual separators. Keep national prefixes, extensions, pauses
        # and URI parameters distinct; never infer a calling region.
        number = re.sub(r'[ ().-]', '', value.lower().removeprefix('tel:'))
        if re.fullmatch(r'\+?[0-9]{7,15}', number):
            return (name, number), types
        return None
    # Unknown types may specify another protocol (e.g. X400). Keep the line
    # exact, outside both INTERNET normalization and subset-based merging.
    if not types <= {'INTERNET', 'HOME', 'WORK', 'PREF'}:
        return None
    local, _, domain = value.partition('@')
    if not local or not re.fullmatch(r'[A-Za-z0-9.-]+', domain) or re.search(r'\s', local):
        return None
    return (name, local, domain.lower()), types - {'INTERNET'}


def simple_endpoints(card):
    version = card['fields']['VERSION'][0]
    for key, _, line, group in parse(card['raw']):
        if not group and key in ('EMAIL', 'TEL') and (field := endpoint(line, version)):
            yield field


def merge(keeper, members, choices, main, *, local_photos=False):
    from card_compare import field_key
    # Each keeper owns its representation. A less specific provider copy
    # must not make us append the other survivor's labels as a second address.
    existing = {key for key, _ in simple_endpoints(keeper)}
    covered = defaultdict(list)
    for card in main:
        for key, types in simple_endpoints(card):
            if key in existing:
                covered[key].append(types)
    available = defaultdict(set)
    for card in members:
        for key, types in simple_endpoints(card):
            available[key].add(frozenset(types))
    options = dict(property_options(members))
    if local_photos:
        options.pop('PHOTO', None)
    require(set(choices) == set(options) and all(
        v in options[k] for k, v in choices.items()), 'Choose each conflicting value.')
    selected = {k: options[k][v] for k, v in choices.items()}
    lines = ['BEGIN:VCARD']
    seen, used, singles = set(), set(), set()
    for card in [keeper] + [m for m in members if m != keeper]:
        version = card['fields']['VERSION'][0]
        bundles = defaultdict(list)
        for index, field in enumerate(parse(card['raw'])):
            key, value, line, group = field
            if key in LOCAL or (local_photos and key == 'PHOTO'):
                if card == keeper:
                    lines.append(line)
                continue
            if key in SINGLE and (not value.strip(' ;') or key in singles or
                                  (key in selected and selected[key] != choice_key(field, version))):
                if key == 'N' and card == keeper and not value.strip(' ;') and not any(
                        v.strip(' ;') for m in members for v in m['fields'].get('N',[])):
                    lines.append(line)
                continue
            if key in SINGLE:
                singles.add(key)
            bundles[group or index].append(field)
        for group, fields in bundles.items():
            bundle = [line.split('.', 1)[1] if prefix else line for _, _, line, prefix in fields]
            if card != keeper and isinstance(group, int) and (field := endpoint(bundle[0], version)):
                key, types = field
                if (any(types <= known for known in covered[key]) or
                        any(types < richer for richer in available[key])):
                    continue
                covered[key].append(types)
            # Compare whole groups, including labels and repeated fields. Emit
            # the original keeper lines, never the canonical comparison keys.
            signature = frozenset(Counter(field_key(f, version) for f in fields).items())
            if signature in seen:
                continue
            seen.add(signature)
            prefix = ''
            if isinstance(group,str):
                if group.casefold() in used:
                    i = len(used)+1
                    while f'item{i}' in used:
                        i += 1
                    group = f'item{i}'
                used.add(group.casefold())
                prefix = group+'.'
            lines.extend(prefix+line for line in bundle)
    require(set(choices) <= singles, 'Unresolved contact fields.')
    return '\r\n'.join([fold(line) for line in lines]+['END:VCARD',''])


def plan(group, members, keepers, choices, confirm_protected=False, confirm_link=False, *, local_photos=False):
    require(not group['indirect'], 'No email or phone shared by every card. Resolve indirect matches first.')
    require(not any(c['unsupported'] for c in members), 'Only individual contacts can be merged.')
    protected = [c for c in members if c['protected']]
    require(len({c['book'] for c in protected}) == len(protected), 'Multiple protected cards in one book.')
    require(not group.get('blocked_reason'), group.get('blocked_reason'))
    require(all(keepers.get(c['book']) == c['id'] for c in protected), 'Keep every protected card.')
    if any(c['account_match'] for c in members):
        require({c['book'] for c in protected} == {c['book'] for c in members},
                'Protect one personal main card in each book first.')
    require(set(keepers) == {c['book'] for c in members}, 'Choose one keeper per book.')
    main = [c for c in members if keepers[c['book']] == c['id']]
    require(len(main) == len(keepers), 'Choose one keeper per book.')
    linked = [c for c in group['cards'] if c.get('linked')]
    if linked:
        require(all(keepers.get(c['book']) == c['id'] for c in linked), 'Keep both linked cards.')
    elif len({c['uid'] for c in main}) > 1:
        require(confirm_link is True and set(keepers) == {'icloud', 'google'},
                'Confirm linking the selected keeper UIDs first.')
    require_compatible([parse(c['raw']) for c in members])
    if local_photos:
        photos = {}
        for c in members:
            photos[c['id']] = Counter()
            for key, _, line, group_name in parse(c['raw']):
                if key == 'PHOTO':
                    require(not group_name, 'Review grouped contact photos before merging.')
                    photos[c['id']][line] += 1
        for c in members:
            require(photos[c['id']] <= photos[keepers[c['book']]],
                    'A duplicate has a different local photo. Review it before merging.')
    after = {c['id']:merge(c,members,choices,main,local_photos=local_photos) if c in main else None for c in members}
    # Distinct lines from different copies can claim the same property identity.
    for c in main:
        pid_context(parse(after[c['id']]))
    for c in protected:
        old = Counter(parse(c['raw']))
        new = Counter(parse(after[c['id']]))
        require(old <= new, 'Cannot remove or replace protected fields. Keep their original values.')
        if old == new:
            after[c['id']] = c['raw']
        else:
            require(confirm_protected is True, 'Confirm adding missing fields to protected cards first.')
    return after