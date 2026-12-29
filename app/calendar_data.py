"""Read-only iCalendar interpretation for activity details and Clear."""
import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from icalendar import Calendar
from icalendar.parser import Contentlines


# Check before parsing: icalendar normalizes PT24H and P1D to the same timedelta.
_DURATION = re.compile(
    r"\+?P(?:\d+[WD]|(?:\d+D)?T(?:\d+H(?:\d+M(?:\d+S)?)?|\d+M(?:\d+S)?|\d+S))",
    re.ASCII | re.IGNORECASE,
)


def _validate_structure(raw):
    # icalendar accepts mismatched END markers and unfinished trailing components.
    stack = []
    allowed = {None: {"VCALENDAR"}, "VCALENDAR": {"VTIMEZONE", "VEVENT"},
               "VTIMEZONE": {"DAYLIGHT", "STANDARD"}, "VEVENT": {"VALARM"}}
    for line in Contentlines.from_ical(raw):
        if not line:
            continue
        key, _, value = line.partition(":")
        if key.upper() == "BEGIN":
            if value.upper() not in allowed.get(stack[-1] if stack else None, ()):
                raise ValueError("unexpected component")
            stack.append(value.upper())
            if stack[-1] == "VEVENT":
                all_day = timed_duration = False
        elif key.upper() == "END":
            if stack[-1] == "VEVENT" and all_day and timed_duration:
                raise ValueError("time duration on all-day event")
            if stack.pop() != value.upper():
                raise ValueError("mismatched component")
        elif stack and stack[-1] == "VEVENT":
            name, params, text = line.parts()
            if name.upper() == "DTSTART":
                all_day = len(text) == 8
            elif name.upper() == "DURATION":
                if params.get("VALUE", "DURATION").upper() != "DURATION" or not _DURATION.fullmatch(text):
                    raise ValueError("invalid duration")
                timed_duration = "T" in text.upper()
            elif name.upper() == "RRULE":
                # The parser silently replaces a repeated UNTIL with the last one.
                if sum(part.startswith("UNTIL=") for part in text.upper().split(";")) > 1:
                    raise ValueError("duplicate UNTIL")
            if "TZID" in params:
                ZoneInfo(params["TZID"])
                if text.upper().endswith("Z"):
                    raise ValueError("TZID with UTC time")
        elif not stack:
            raise ValueError("outside calendar")
    if stack:
        raise ValueError("incomplete resource")


def _events(raw, strict=False):
    if strict:
        _validate_structure(raw)
    cal = Calendar.from_ical(raw)
    if strict and any(part.errors for part in cal.walk()):
        raise ValueError("calendar parse error")
    events = [part for part in cal.subcomponents if part.name == "VEVENT"]
    master, = (ev for ev in events if "RECURRENCE-ID" not in ev)
    if len(events) > 1 and (not master.get("UID") or any(
            ev.get("UID") != master["UID"] for ev in events)):
        raise ValueError("unrelated events")
    return master, events


def _local(prop, zone):
    value = prop.dt
    kind = "DATE-TIME" if isinstance(value, datetime) else "DATE"
    if prop.params.get("VALUE", kind).upper() != kind:
        raise ValueError("inconsistent date type")
    if "TZID" in prop.params:
        source = ZoneInfo(prop.params["TZID"])
        if not isinstance(value, datetime) or value.tzinfo != source:
            raise ValueError("unresolved TZID")
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(zone)
    if not isinstance(value, date):
        raise ValueError("not a calendar date")
    return value


def describe(raw, zone):
    title = None
    try:
        event, _ = _events(raw)
        title = str(event.get("SUMMARY", "")).strip() or None
        start = _local(event["DTSTART"], ZoneInfo(zone))
        if isinstance(start, datetime):
            return title, start.replace(tzinfo=None).isoformat(" ", timespec="minutes")
        return title, f"{start} · Ganztägig"
    except Exception:
        return title, None


def _day(prop, zone):
    value = _local(prop, zone)
    return value.date() if isinstance(value, datetime) else value


def classify(raw: str, cutoff: date, zone: str) -> str:
    try:
        master, events = _events(raw, strict=True)
        if not isinstance(master.get("UID"), str) or not master["UID"].strip():
            return "invalid"
        start = master["DTSTART"].dt
        if "RRULE" in master:
            rule = master["RRULE"]
            if len(rule["FREQ"]) != 1 or any(rule.get(k, [1])[0] <= 0 for k in ("INTERVAL", "COUNT")):
                return "invalid"
            if "UNTIL" in rule:
                if "COUNT" in rule or len(rule["UNTIL"]) != 1:
                    return "invalid"
                until = rule["UNTIL"][0]
                if type(until) is not type(start):
                    return "invalid"
                if isinstance(start, datetime):
                    expected_offset = None if start.tzinfo is None else timedelta(0)
                    if until.utcoffset() != expected_offset:
                        return "invalid"
                if until < start:
                    return "invalid"
        local = ZoneInfo(zone)
        series = "RRULE" in master or "RDATE" in master
        if not series and "EXDATE" in master:
            return "invalid"

        def occurrence(prop):
            if type(prop.dt) is not type(start) or (
                    isinstance(start, datetime) and (start.tzinfo is None) != (prop.dt.tzinfo is None)):
                raise ValueError("incompatible occurrence")
            return _day(prop, local)

        days = [occurrence(master["DTSTART"])]
        seen = set()
        for ev in events:
            if "DURATION" in ev and ("DTEND" in ev or ev["DURATION"].dt <= timedelta(0)):
                return "invalid"
            if "DTEND" in ev:
                occurrence(ev["DTEND"])
                if ev["DTEND"].dt <= ev["DTSTART"].dt:
                    return "invalid"
            if ev is master:
                continue
            if not series or "RRULE" in ev or "RDATE" in ev:
                return "invalid"
            original = ev["RECURRENCE-ID"]
            if original.dt in seen or "RANGE" in original.params:
                return "invalid"
            seen.add(original.dt)
            days.extend((occurrence(original), occurrence(ev["DTSTART"])))

        # RRULE expands forward from DTSTART. Explicit dates can precede it.
        for name in ("RDATE", "EXDATE"):
            groups = master.get(name, [])
            for group in groups if isinstance(groups, list) else [groups]:
                days.extend(occurrence(prop) for prop in group.dts)
        if min(days) < cutoff:
            return "protected" if series else "outside"
        return "selected"
    except Exception:
        return "invalid"
