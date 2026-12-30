"""Retry policy, reconciliation and log filtering for vdirsyncer 0.20."""
from __future__ import annotations

import re
from urllib.parse import quote, quote_plus

import parser

# Match status codes in error context, not arbitrary numbers in item URLs.
_PERMANENT = re.compile(
    r"(?:^|:\s*|\bHTTP(?:/\d\.\d)?\s+|\bstatus[=: ]+)(?:400|401|403|404|405|"
    r"409|410|412|413|415|422|501)\b"
    r"|(?:^|:\s*)(?:aborted|not found|precondition failed|bad request)\b"
    r"|\b(?:unauthorized|forbidden|invalid_grant|invalid_client|access_denied|"
    r"invalid credentials|invalid[_ ]token|authentication failed|permission denied|read[- ]only|"
    r"certificate[_ ]verify[_ ]failed|cancelled|canceled|keyboardinterrupt|"
    r"vdirsyncer discover|was completely emptied|one item changed on both sides|"
    r"multiple items with the same UID|don't support `collections|"
    r"(?:pair|collection|storage) \S+ (?:does not exist|not found)|"
    r"invalid (?:config(?:uration)?|general section|value for|url)|"
    r"config(?:uration)? error|error during reading config|no such file or directory)\b",
    re.I,
)


def should_retry(rc: int, parsed: parser.ParsedRun, rejected: str | None) -> bool:
    if rejected or rc < 0 or rc in (130, 137, 143):
        return False
    if not parsed.errors:
        return rc != 0 and not parsed.skipped
    return not any(_PERMANENT.search(error) for error in parsed.errors)


def merge(first: parser.ParsedRun, second: parser.ParsedRun) -> parser.ParsedRun:
    """Reconcile parsed outcomes, never raw pre-write announcements.

    The parser owns pending/failed writes (only it sees log order). For
    repeated operations keep the latest outcome, including a later skip.
    """
    outcomes = {}
    for attempt in (first, second):
        for item in (*attempt.activities, *attempt.skipped):
            key = (item.action, item.ident, item.dest_storage, item.collection)
            outcomes.pop(key, None)
            outcomes[key] = item
    return parser.ParsedRun(
        activities=[a for a in outcomes.values() if isinstance(a, parser.Activity)],
        skipped=[s for s in outcomes.values() if isinstance(s, parser.Skip)],
        errors=list(second.errors),
        warnings=list(dict.fromkeys(first.warnings + second.warnings)),
        synced_collections=list(dict.fromkeys(first.synced_collections + second.synced_collections)),
    )


_MASK = "«redacted»"
# click_log prefixes *each* debug line, including arbitrary response bodies.
# Retain structure, never the request URL, headers, source lines or body.
_REQUEST = re.compile(r"debug: (PUT|GET|DELETE|POST|REPORT|PROPFIND|PROPPATCH|OPTIONS|HEAD) (\S+)")
_FRAME = re.compile(r'debug: +File "[\w./-]+\.py", line \d+, in [\w<>]+')
_INFO = re.compile(
    r'(?:-c [\w./-]+ (?:sync|discover)(?: --list)? [\w.-]+|'
    r'[\w.-]+:|  - "[^\r\n]*"(?: \(".*"\))?|Syncing \S+|Discovering collections for pair \S+|'
    r'Copying \((?:uploading|updating)\) item .+ to \S+|Deleting item .+ from \S+)'
)
# In diagnostics keep the cause before any opaque data. Cutting the entire
# suffix handles quoted dicts, embedded spaces and truncated values alike.
_SENSITIVE = re.compile(
    r"<[/!?\w]|\b(?:basic|bearer)\s+|"
    r"\b(?:authorization(?:_response)?|(?:set-)?cookie|(?:access_|refresh_|id_)?token|"
    r"client_(?:id|secret)|password|passwd|secret|api[_-]?key|code|request body|"
    r"response body|item content)[\"']?\s*[:=]|"
    r"(?<!/)\b(?:BEGIN|END|UID|SUMMARY|DESCRIPTION|LOCATION|ATTENDEE|ORGANIZER|DTSTART|DTEND|"
    r"RRULE|RDATE|EXDATE|DTSTAMP|RECURRENCE-ID|GEO|ATTACH|PHOTO|FN|N|ADR|TEL|EMAIL|NOTE|ORG|BDAY|CATEGORIES|URL|X-[\w-]+)[:;]",
    re.I,
)


def sanitize(line: str, secret_env: dict[str, str]) -> str:
    """Filter one physical output line before parsing or persistence."""
    if not line:
        return line
    request = _REQUEST.fullmatch(line)
    if request:
        suffix = re.search(r"\.(ics|vcf)(?=[?#]|$)", request[2], re.I)
        return f"debug: {request[1]} {_MASK}{suffix[0].lower() if suffix else ''}"
    if line.lower().startswith("debug:"):
        if not (_FRAME.fullmatch(line) or re.fullmatch(r"debug: [1-5]\d\d", line)):
            return "debug: " + _MASK
    elif not (parser.classify_line(line) or _INFO.fullmatch(line)):
        return _MASK  # unprefixed/folded data, including oversized line fragments
    line = re.sub(r"https?://\S+", _MASK, line, flags=re.I)
    sensitive = _SENSITIVE.search(line)
    if sensitive:
        line = line[:sensitive.start()] + _MASK
    # Policy flags are not credentials. Never exempt the same value under
    # another key: even a one-character password must still be redacted.
    secrets = (v for k, v in secret_env.items() if v and not (
        (k == 'CACS_GUARD_MIRROR' and v in ('0', '1')) or
        (k == 'CACS_GUARD_PHOTO_POLICY' and v in ('sync', 'local'))))
    for secret in sorted(secrets, key=len, reverse=True):
        for value in (quote(secret, safe=""), quote_plus(secret), secret):
            line = line.replace(value, _MASK)
    return line
