"""Conservative read-back comparison. Never expose contact data in diagnostics."""
import base64
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import date

import dup_cards as cards


_PUBLIC = cards.SINGLE | cards.LOCAL | {
    'ADR', 'TEL', 'EMAIL', 'URL', 'IMPP', 'X-ABLABEL', 'X-ABADR', 'CATEGORIES',
    'GEO', 'TZ', 'RELATED', 'KEY', 'LANG', 'MEMBER', 'XML', 'LABEL', 'X-SOCIALPROFILE',
}


def _date(value):
    match = re.fullmatch(r'([0-9]{4})-?([0-9]{2})-?([0-9]{2})', value)
    if match and value.count('-') in (0, 2):
        return date(*map(int, match.groups()))
    match = re.fullmatch(r'--([0-9]{2})-?([0-9]{2})', value)
    if match:
        return 'partial', date(2000, *map(int, match.groups()))


def _components(name, value, *, nfc=False):
    # Preserve escapes, including literal backslashes before a delimiter.
    parts = ['']
    for token in re.findall(r'\\.|[^\\;]+|.', value):
        # A combining mark after an escaped newline must not compose with its n.
        if nfc and not token.startswith('\\'):
            token = unicodedata.normalize('NFC', token)
        if token == ';' and name != 'NOTE':
            parts.append('')
        else:
            parts[-1] += r'\n' if token == r'\N' else token
    if len(parts) <= {'ADR': 7, 'N': 5}.get(name, len(parts)):
        while len(parts) > 1 and not parts[-1]:
            parts.pop()
    return tuple(parts)


def _photo(params, value):
    options = {}
    for param in params.lower().split(';')[1:]:
        key, _, content = param.partition('=')
        if key in options or not content:
            return None
        options[key] = content
    media = options.pop('mediatype', '')
    if 'type' in options:
        kind = options.pop('type')
        if kind not in {'jpeg', 'png', 'gif', 'webp', 'heic', 'tiff'} or media:
            return None
        media = 'image/' + kind
    encoding = options.pop('encoding', None)
    if encoding in {'b', 'base64'}:
        if options.pop('value', 'binary') != 'binary':
            return None
    elif encoding is None and options.pop('value', 'uri') == 'uri':
        header, _, value = value.partition(',')
        match = re.fullmatch(r'data:(image/[a-z0-9.+-]+);base64', header.lower())
        if not match or (media and media != match[1]):
            return None
        media = match[1]
    else:
        return None
    if options or not value:
        return None
    try:
        return media, base64.b64decode(value, validate=True)
    except ValueError:
        return None


def field_key(field, version, *, cross_book=False):
    """Hashable field identity; the caller owns group association."""
    name, value, line, group = field
    if group:
        line = line[len(group) + 1:]
    if name in {'TEL', 'EMAIL'} and (endpoint := cards.endpoint(line, version)):
        address, types = endpoint
        return name, address, frozenset(types)
    header = line[:-(len(value) + 1)]
    params = header[len(name):]
    if name in {'BDAY', 'ANNIVERSARY'} and params.upper() in {'', ';VALUE=DATE'}:
        try:
            if day := _date(value):
                return name, params.upper(), day
        except ValueError:
            pass
    if name in {'ADR', 'N', 'ORG', 'NOTE'} and re.fullmatch(
            r'(?:;TYPE=[A-Z0-9-]+(?:,[A-Z0-9-]+)*)*', params, re.I | re.ASCII):
        types = sorted(params.upper().replace(';TYPE=', ',').split(',')[1:])
        return name, tuple(types), _components(name, value, nfc=cross_book and name == 'NOTE')
    if name == 'URL' and re.fullmatch(r'https?://[a-z0-9.-]+(?::[0-9]+)?/?', value,
                                      re.ASCII | re.I):
        return name, params, value.lower().removesuffix('/')
    if name == 'PHOTO' and (photo := _photo(params, value)):
        return name, photo
    return name, line


def _mobile_key(field, version, counts, *, cross_book):
    _, value, line, group = field
    header = line[:-(len(value) + 1)]
    if cross_book:
        value = re.sub(r'(?<=[0-9]) {2,}(?=[0-9])', ' ', value)
    identity = cards.identity('TEL', value)
    if not identity or counts[identity] != 1 or not re.fullmatch(
            r'(?:tel:)?\+?(?:[0-9]+|\([0-9]+\))(?:[ .-]?(?:[0-9]+|\([0-9]+\)))*',
            value, re.I | re.ASCII):
        return None
    if group:
        header = header[len(group) + 1:]
    # Keep numeric preference separate from TYPE=PREF; reject opaque parameters.
    header, *params = header.split(';')
    pref = None
    type_count = value_count = 0
    for param in params:
        if re.fullmatch(r'PREF=(?:[1-9][0-9]?|100)', param, re.I | re.ASCII):
            if pref:
                return None
            pref = param.split('=')[1]
        else:
            if param.upper().startswith('TYPE='):
                type_count += 1 + param.count(',')
            elif param.upper().startswith('VALUE='):
                value_count += 1
            header += ';' + param
    endpoint = cards.endpoint(header + ':' + value, version)
    if endpoint:
        address, types = endpoint
        if value_count > 1 or type_count != len(types) or (pref and 'PREF' in types):
            return None
        if 'CELL' in types and types <= {'CELL', 'VOICE', 'PREF'}:
            return 'TEL', address, 'PREF' in types, pref


def _index(raw, cross_book, photo_policy):
    fields = cards.parse(raw)
    uids = [value for name, value, _, _ in fields if name == 'UID']
    cards.require(len(uids) == 1 and uids[0].strip(), 'UID: missing or ambiguous')
    cards.require_compatible([fields])
    ignored = {'REV', 'PRODID'}
    if cross_book:
        if photo_policy == 'local':
            ignored.add('PHOTO')
        ignored |= {'UID', 'SOURCE'} | cards.ME
    by_name = defaultdict(Counter)
    version = next(value for name, value, _, _ in fields if name == 'VERSION')
    groups = defaultdict(Counter)
    counts = Counter(cards.identity('TEL', value) for name, value, _, _ in fields if name == 'TEL')
    spellings = {}
    for field in fields:
        name, _, line, group = field
        # parse() uppercases names; non-ASCII lookalikes must not become metadata.
        prefix = line.split(';', 1)[0].split(':', 1)[0]
        cards.require(prefix.isascii(), 'Invalid property name.')
        if group:
            cards.require(spellings.setdefault(group.lower(), group) == group,
                          'Ambiguous group spelling.')
        if name in ignored:
            continue
        mobile = _mobile_key(field, version, counts, cross_book=cross_book) if name == 'TEL' else None
        key = mobile or field_key(field, version, cross_book=cross_book)
        by_name[name][key] += 1
        if group:
            groups[group][key] += 1
    bundles = Counter(frozenset(group.items()) for group in groups.values())
    return by_name, bundles


def differences(expected_raw: str, actual_raw: str, *, cross_book=False,
                photo_policy='sync') -> list[str]:
    try:
        left, old = _index(expected_raw, cross_book, photo_policy)
        right, new = _index(actual_raw, cross_book, photo_policy)
    except cards.Invalid:
        return ['vCard: invalid format, UID, VERSION or PID']
    changed_groups = {key[0] for bundle in (old - new) | (new - old) for key, _ in bundle}
    reasons = []
    for name in sorted(left.keys() | right.keys()):
        label = name if name in _PUBLIC else 'custom property'
        if left[name].total() != right[name].total():
            reasons.append(f'{label}: count changed')
        elif left[name] != right[name]:
            reasons.append(f'{label}: content changed')
        elif name in changed_groups:
            reasons.append(f'{label}: group changed')
    return reasons


def _phone(field):
    _, value, line, _ = field
    types, prefs = [], []
    header = line[:-(len(value) + 1)]
    for param in re.findall(r';((?:"[^"]*"|[^;"])+)', header):
        key, _, content = param.partition('=')
        if key.upper() == 'TYPE':
            for kind in content.upper().split(','):
                kind = kind.strip('"')
                if kind == 'PREF':
                    prefs.append('Yes')
                elif re.fullmatch('[A-Z0-9-]+', kind):
                    types.append(kind)
        elif key.upper() == 'PREF':
            prefs.append(content if re.fullmatch('[1-9][0-9]?|100', content) else 'Unknown')
    if (';ENCODING=' in header.upper() or ';VALUE=BINARY' in header.upper()
            or not re.fullmatch(r'(?:tel:)?[+0-9*#(). /,-]+(?:;ext=[0-9]+)?', value, re.I | re.ASCII)):
        value = 'Unsupported format'
    return dict(number=value, types=types, pref=', '.join(prefs) or 'No')


def contact_details(icloud_raw, google_raw, photo_policy):
    """Private scan response only. Never return image content or references."""
    details = {}
    photos = []
    for book, raw in [('icloud', icloud_raw), ('google', google_raw)]:
        try:
            fields = cards.parse(raw)
        except cards.Invalid:
            return {}
        phones = [_phone(field) for field in fields if field[0] == 'TEL']
        images = Counter(field_key(field, None) for field in fields if field[0] == 'PHOTO')
        details[book] = dict(phones=phones, photo_count=images.total())
        photos.append(images)
    status = 'Same' if photos[0] == photos[1] else 'Different'
    details['photo_status'] = status if any(photos) else 'None'
    if photo_policy == 'local':
        details['photo_status'] += ' · kept local'
    return details