"""One-to-one, explicit endpoint bindings. Never infer identity from contact fields."""
import hashlib
import json
from pathlib import Path


def link_path(guard):
    return Path(guard).with_suffix('.links.json')


def validate_links(guard, links):
    if not isinstance(links, list):
        raise ValueError('Invalid link inventory.')
    uids, resources = set(), set()
    for link in links:
        if not isinstance(link, dict) or set(link) != {'icloud', 'google'}:
            raise ValueError('Invalid contact link.')
        for book, endpoint in link.items():
            if not isinstance(endpoint, dict) or set(endpoint) != {'uid', 'href'} or not all(
                    isinstance(v, str) and v.strip() and not any(ord(ch) < 32 for ch in v)
                    for v in endpoint.values()):
                raise ValueError('Invalid contact endpoint.')
            uid, resource = endpoint['uid'], (book, endpoint['href'])
            if uid in uids or resource in resources:
                raise ValueError('Contact identity already linked.')
            uids.add(uid)
            resources.add(resource)
    body = dict(version=1, scope=Path(guard).name, links=links)
    body['checksum'] = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    return body


def read_links(guard):
    path = link_path(guard)
    try:
        doc = json.loads(path.read_text())
    except FileNotFoundError:
        return []
    if not isinstance(doc, dict) or doc != validate_links(guard, doc.get('links')):
        raise ValueError('Contact links damaged or moved.')
    return doc['links']


def write_links(guard, links):
    from dup_local import atomic
    atomic(link_path(guard), json.dumps(validate_links(guard, links)).encode())
