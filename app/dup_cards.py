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


def groups(rows):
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
    components = defaultdict(list)
    for c in rows:
        components[root(c['uid'])].append(c)
    for members in components.values():
        counts = Counter(c['uid'] for c in members)
        if len(counts) < 2:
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
        blocked_reason = ''
        if primary is None:
            confidence = 'Blocked · no shared keeper UID'
            blocked_reason = 'No shared keeper UID across address books. Check originals and protected cards before merging.'
        suggested = {}
        for c in protected + members:
            if c['uid'] == primary:
                suggested.setdefault(c['book'], c['id'])
        public = []
        for c in members:
            view = {k:c[k] for k in ('book','id','label','fields','protected','locked','unsupported','account_match')}
            view['fields'] = {k:[display(k,v) for v in vals] for k,vals in c['fields'].items()}
            view['recommended'] = c['id'] == suggested.get(c['book'])
            public.append(view)
        yield dict(id=digest(sorted((c['id'], c['etag'], c['raw'], c['account_match']) for c in members)),
                   cards=public, label=members[0]['label'], confidence=confidence,
                   blocked_reason=blocked_reason, indirect=not common, conflicts=conflicts(members)), members

ME = {'X-ABME','X-AB-ME','X-APPLE-ME','X-ME','X-IS-ME','X-SELF',
      'X-ADDRESSBOOKSERVER-ME','X-ADDRESSBOOKSERVER-ME-CARD'}
LOCAL = {'VERSION','UID','PRODID','REV','CLIENTPIDMAP','SOURCE'} | ME
SINGLE = {'N','FN','BDAY','ANNIVERSARY','ORG','TITLE','ROLE','NOTE','GENDER','NICKNAME',
          'PHOTO','LOGO','SOUND','KIND','X-PHONETIC-FIRST-NAME','X-PHONETIC-LAST-NAME'}


def display(key, value):
    if key in {'PHOTO','LOGO','SOUND','KEY'} or len(value) > 1024:
        return f'{key} [{digest(value)[:20]}]'
    return value


def property_options(members):
    options = defaultdict(dict)
    for c in members:
        for key, value, line, _ in parse(c['raw']):
            if key in SINGLE and value.strip(' ;'):
                # Preserve simple choices, but include parameters and group names when present.
                label = display(key, value if line == key + ':' + value else line)
                options[key][line] = label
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


def merge(keeper, members, choices):
    options = dict(property_options(members))
    require(set(choices) == set(options) and all(
        v in options[k] for k, v in choices.items()), 'Choose each conflicting value.')
    selected = {k: options[k][v] for k, v in choices.items()}
    lines = ['BEGIN:VCARD']
    seen, used, singles = set(), set(), set()
    for card in [keeper] + [m for m in members if m != keeper]:
        bundles = defaultdict(list)
        for index,(key,value,line,group) in enumerate(parse(card['raw'])):
            if key in LOCAL:
                if card == keeper:
                    lines.append(line)
                continue
            if key in SINGLE and (not value.strip(' ;') or key in singles or
                                  (key in selected and selected[key] != line)):
                if key == 'N' and card == keeper and not value.strip(' ;') and not any(
                        v.strip(' ;') for m in members for v in m['fields'].get('N',[])):
                    lines.append(line)
                continue
            if key in SINGLE:
                singles.add(key)
            bundles[group or index].append(line.split('.',1)[1] if group else line)
        for group, bundle in bundles.items():
            signature = tuple(sorted(bundle))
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


def plan(group, members, keepers, choices, confirm_protected=False):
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
    require(len(main) == len(keepers) and len({c['uid'] for c in main}) == 1,
            'Choose matching keeper UIDs in both books to avoid another sync duplicate.')
    after = {c['id']:merge(c,members,choices) if c in main else None for c in members}
    for c in protected:
        old = Counter(parse(c['raw']))
        new = Counter(parse(after[c['id']]))
        require(old <= new, 'Cannot remove or replace protected fields. Keep their original values.')
        if old == new:
            after[c['id']] = c['raw']
        else:
            require(confirm_protected is True, 'Confirm adding missing fields to protected cards first.')
    return after
