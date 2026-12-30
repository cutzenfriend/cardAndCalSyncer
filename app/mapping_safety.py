"""Bind provider writes to configured collections, not just local short names."""


def checked_deltas(deltas, mapping):
    sides = deltas.get(mapping[0])
    if (not sides or len(sides) != 2 or len(mapping) < 3 or
            any(not isinstance(delta, dict) or not expected or delta.get('collection') != expected
                for delta, expected in zip(sides, mapping[1:3]))):
        raise ValueError('Collection target changed or missing; reload collections')
    return sides


def linked_mappings(cfg, pair, collection):
    """Other mappings sharing a selected account + collection on either side."""
    selected = cfg['pairs'].get(pair, {})
    service = selected.get('service', 'calendar')

    def endpoints(p, m):
        return {(p['a'], m[1]), (p['b'], m[2])}

    names = set()
    books = set()
    for m in selected.get('collections', []):
        if collection is None or m[0] == collection:
            names.add(m[0])
            books.update(endpoints(selected, m))
    if not books:
        return
    for pid, p in cfg['pairs'].items():
        if p.get('service', 'calendar') != service:
            continue
        for m in p.get('collections', []):
            if pid == pair and m[0] in names:
                continue
            if books & endpoints(p, m):
                yield pid, m