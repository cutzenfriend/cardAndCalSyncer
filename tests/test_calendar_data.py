import unittest
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from calendar_data import classify
import enrich


def calendar(*parts):
    return "BEGIN:VCALENDAR\nVERSION:2.0\n" + "\n".join(parts) + "\nEND:VCALENDAR\n"


def event(fields, uid="a"):
    return f"BEGIN:VEVENT\nUID:{uid}\n{fields}\nEND:VEVENT"


class Display(unittest.TestCase):
    def test_timezone_and_alarm_are_not_the_event(self):
        raw = calendar("""BEGIN:VTIMEZONE
TZID:Europe/Berlin
BEGIN:STANDARD
DTSTART:19701025T030000
TZOFFSETFROM:+0200
TZOFFSETTO:+0100
END:STANDARD
END:VTIMEZONE""", event(r"""DTSTART;TZID=Europe/Berlin:20270101T120000
BEGIN:VALARM
SUMMARY:Alarm
END:VALARM
SUMMARY:Büro\, A\; B
  & C"""))
        self.assertEqual(enrich.parse_item(raw), ("Büro, A; B & C", "2027-01-01 12:00"))
        self.assertEqual(classify(raw, date(2027, 1, 1), "Europe/Berlin"), "selected")

    def test_local_time(self):
        for start, expected in [
            (":20261231T230000Z", "2027-01-01 00:00"),
            (":20270701T120000Z", "2027-07-01 14:00"),
            (":20270328T005900Z", "2027-03-28 01:59"),
            (":20270328T010000Z", "2027-03-28 03:00"),
            (";TZID=America/New_York:20270101T120000", "2027-01-01 18:00"),
            (":20270101T120000", "2027-01-01 12:00"),
            (";VALUE=DATE:20270101\nDTEND;VALUE=DATE:20270103", "2027-01-01 · Ganztägig"),
            (";TZID=Unknown/City:20270101T120000", None),
            (":20270230T120000", None),
        ]:
            with self.subTest(start=start):
                raw = calendar(event("SUMMARY:A\nDTSTART" + start))
                self.assertEqual(enrich.parse_item(raw), ("A", expected))
        self.assertEqual(enrich.parse_item(calendar(event("SUMMARY:A"))), ("A", None))
        self.assertEqual(enrich.parse_item("BEGIN:VCARD\nFN:Än\n ne\nEND:VCARD"), ("Änne", None))

    def test_only_unique_master(self):
        exception = event("RECURRENCE-ID:20270102T120000Z\nSUMMARY:X\nDTSTART:20270102T130000Z")
        main = event("SUMMARY:M\nDTSTART:20270101T120000Z\nRRULE:FREQ=DAILY")
        self.assertEqual(enrich.parse_item(calendar(exception, main)), ("M", "2027-01-01 13:00"))
        self.assertEqual(enrich.parse_item(calendar(main, event("SUMMARY:B", "b"))), (None, None))

class Activity(unittest.IsolatedAsyncioTestCase):
    async def test_configured_zone_in_both_paths(self):
        store, db, storage = Mock(), Mock(), Mock()
        store.get.return_value = {
            "display_timezone": "America/New_York",
            "accounts": {"a": {"cal_url": "https://local.invalid"}},
            "pairs": {"p": {"a": "a", "b": "b", "collections": [["c"]]}},
        }
        raw = calendar(event("SUMMARY:A\nDTSTART:20270101T010000Z"))
        storage.get = AsyncMock(return_value=(SimpleNamespace(raw=raw, uid="a"), "etag"))

        async def listing():
            yield "href", "etag"

        storage.list = listing
        db.set_titles_by_uid.return_value = 1
        with patch("enrich._collection_deltas", return_value={}), \
                patch("enrich._hrefs", return_value=("href", None)), \
                patch("vdirsyncer.cli.utils.storage_instance_from_config", AsyncMock(return_value=storage)):
            await enrich.enrich(store, db, [dict(activity_id=1, pair_id="p", collection="c", uid="a")])
            await enrich.resolve(store, db, "p")
        db.set_activity_detail.assert_called_once_with(1, "A", "2026-12-31 20:00")
        db.set_titles_by_uid.assert_called_once_with("c", "a", "A", "2026-12-31 20:00")

class Clear(unittest.TestCase):
    def classify(self, raw, zone="Europe/Berlin"):
        return classify(raw, date(2027, 1, 1), zone)

    def test_inclusive_local_day(self):
        raw = calendar(event("DTSTART:20261231T230000Z"))
        self.assertEqual(self.classify(raw), "selected")
        self.assertEqual(self.classify(raw, "UTC"), "outside")
        self.assertEqual(self.classify(calendar(event("DTSTART;VALUE=DATE:20270101"))), "selected")
        self.assertEqual(self.classify(calendar(event("DTSTART:20261231T235959"))), "outside")

    def test_invalid_or_ambiguous_never_selected(self):
        good = event("DTSTART:20270101T120000Z")
        for raw in ["garbage", calendar(), calendar(good, good), calendar(good, event("DTSTART:20270102T120000Z", "b")),
                    calendar(good, "BEGIN:VTODO\nUID:b\nEND:VTODO"), calendar(good.replace("UID:a\n", "")),
                    calendar(good.replace("END:VEVENT", "END:OTHER")), calendar(good) * 2,
                    calendar(event("SUMMARY:A")), calendar(event("DTSTART:20270230")),
                    calendar(event("DTSTART;TZID=Unknown/City:20270101T120000")),
                    calendar(event("DTSTART:20270101T120000Z\nDTSTART:bad")),
                    calendar(event("DTSTART:20270101T120000Z\nDTEND:bad")),
                    calendar(event("DTSTART:20270101T120000Z\nRRULE:bad")),
                    calendar(event("RECURRENCE-ID:20270101T120000Z\nDTSTART:20270102T120000Z"))]:
            with self.subTest(raw=raw):
                self.assertEqual(self.classify(raw), "invalid")

    def test_recurrences_include_original_and_moved_dates(self):
        main = event("DTSTART:20270101T120000Z\nRRULE:FREQ=DAILY")
        old = "20261230T120000Z"
        new = "20270102T120000Z"
        for original, moved, status in [(old, new, "protected"), (new, old, "protected"),
                                        (new, "20270103T120000Z", "selected")]:
            override = event(f"RECURRENCE-ID:{original}\nDTSTART:{moved}")
            with self.subTest(original=original, moved=moved):
                self.assertEqual(self.classify(calendar(override, main)), status)
                self.assertEqual(self.classify(calendar(main, override, override)), "invalid")
        self.assertEqual(self.classify(calendar(event(f"DTSTART:{old}\nRRULE:FREQ=DAILY"))), "protected")
        self.assertEqual(self.classify(calendar(event(f"DTSTART:{new}\nRDATE:{new},{old}"))), "protected")
        self.assertEqual(self.classify(calendar(event(f"DTSTART:{new}\nRDATE;TZID=Bad/Zone:20270103T120000"))), "invalid")

    def test_event_duration(self):
        timed = 'DTSTART:20270101T120000Z\n'
        day = 'DTSTART;VALUE=DATE:20270101\n'
        for fields in [timed + 'DTEND:20270101T130000Z\nDURATION:PT1H',
                       timed + 'DURATION:-PT1H', timed + 'DURATION:PT0S',
                       timed + 'DURATION:P1W1D', timed + 'DURATION:bad',
                       timed + 'DURATION:PT1H\nDURATION:PT2H',
                       day + 'DURATION:PT24H']:
            with self.subTest(fields=fields):
                self.assertEqual(self.classify(calendar(event(fields))), 'invalid')
        for fields in [timed + 'DURATION:PT1H30M', day + 'DURATION:P1W']:
            self.assertEqual(self.classify(calendar(event(fields))), 'selected')

    def test_rule_end_matches_start(self):
        day = ';VALUE=DATE:20270101'
        floating = ':20270101T120000'
        utc = floating + 'Z'
        zoned = ';TZID=Europe/Berlin' + floating
        for start, until, expected in [
            (utc, '20270102T120000Z;COUNT=2', 'invalid'),
            (utc, '20270102', 'invalid'),
            (day, '20270102T120000Z', 'invalid'),
            (floating, '20270102T120000Z', 'invalid'),
            (utc, '20270102T120000', 'invalid'),
            (zoned, '20270102T120000', 'invalid'),
            (utc, '20270101T115959Z', 'invalid'),
            (day, '20270102,20270103', 'invalid'),
            (day, '20270102;UNTIL=20270103', 'invalid'),
            (day, '20270102', 'selected'),
            (floating, '20270102T120000', 'selected'),
            (utc, '20270101T120000Z', 'selected'),
            (zoned, '20270101T110000Z', 'selected'),
        ]:
            with self.subTest(start=start, until=until):
                fields = f'DTSTART{start}\nRRULE:FREQ=DAILY;UNTIL={until}'
                self.assertEqual(self.classify(calendar(event(fields))), expected)

    def test_inconsistent_dates_and_rules(self):
        for fields in ["DTSTART;VALUE=DATE:20270101T120000Z",
                       "DTSTART;TZID=Europe/Berlin:20270101T120000Z",
                       "DTSTART:20270101T120000Z\nDTEND:20261231T120000Z",
                       "DTSTART:20270101T120000Z\nRRULE:FREQ=DAILY;INTERVAL=-1",
                       "DTSTART:20270101T120000Z\nRDATE;VALUE=DATE:20270102",
                       "DTSTART:20270101T120000Z\nEXDATE:20270102T120000Z"]:
            with self.subTest(fields=fields):
                self.assertEqual(self.classify(calendar(event(fields))), "invalid")
