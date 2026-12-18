from datetime import date, datetime, timedelta

import pytest

from calendarbot.caldav import CalDAVError
from calendarbot.models import Calendar, NewEvent
from calendarbot.service import CalDAVCalendarService
from calendarbot.tz import get_tz

DEN = get_tz("America/Denver")
PERS = Calendar("https://x/user/personal/", "Personal Stuff", "America/Denver")
WORK = Calendar("https://x/user/work/", "Work", "Asia/Tokyo")


def vevent(uid, summary, dtstart, dtend, extra=""):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//t//EN\r\nBEGIN:VEVENT\r\n"
            f"UID:{uid}\r\nDTSTAMP:20261201T000000Z\r\n{dtstart}\r\n{dtend}\r\n"
            f"SUMMARY:{summary}\r\n{extra}END:VEVENT\r\nEND:VCALENDAR\r\n")


class FakeClient:
    def __init__(self, cals, data=None, put_errors=()):
        self.cals, self.data = cals, data or {}
        self.put_errors = list(put_errors)
        self.puts, self.queries = [], []

    async def discover(self):
        return self.cals

    async def query(self, cal, start, end):
        self.queries.append(cal.name)
        return self.data.get(cal.url, [])

    async def put(self, cal, uid, ics):
        self.puts.append((cal, uid, ics))
        if self.put_errors:
            raise self.put_errors.pop(0)
        return f"{cal.url}{uid}.ics"


def svc(client, default="", tz=""):
    return CalDAVCalendarService(client, default, tz, None)


async def test_default_selection_and_tz():
    s = svc(FakeClient([WORK, PERS]), default="personal-stuff")
    await s.refresh()
    # slug "personal" matches only the slug; "personal-stuff" matches nothing -> first
    assert s.default_calendar() is WORK

    s = svc(FakeClient([WORK, PERS]), default="PERSONAL")
    await s.refresh()
    assert s.default_calendar() is PERS
    assert (s.tz_name, s.tz_source) == ("America/Denver", "calendar")

    s = svc(FakeClient([WORK, PERS]), default="personal stuff")
    await s.refresh()
    assert s.default_calendar() is PERS

    s = svc(FakeClient([WORK, PERS]), tz="Europe/Paris")
    await s.refresh()
    assert (s.tz_name, s.tz_source, s.default_calendar()) == ("Europe/Paris", "config", WORK)

    s = svc(FakeClient([Calendar("https://x/a/", "A")]))
    await s.refresh()
    assert (s.tz_name, s.tz_source) == ("UTC", "fallback")


async def test_get_calendar_and_ensure_ready():
    s = svc(FakeClient([WORK, PERS]), default="work")
    assert not s.ready
    await s.ensure_ready()
    assert s.ready
    assert s.get_calendar(None) is WORK and s.get_calendar("") is WORK
    assert s.get_calendar("PERSONAL") is PERS
    assert s.get_calendar("personal stuff") is PERS
    assert s.get_calendar("nope") is None


async def test_find_events_filter_sort_all():
    data = {
        PERS.url: [("h1", vevent("1", "Dentist", "DTSTART;TZID=America/Denver:20261222T150000",
                                 "DTEND;TZID=America/Denver:20261222T160000", "LOCATION:Main St\r\n")),
                   ("h2", vevent("2", "Holiday", "DTSTART;VALUE=DATE:20261222",
                                 "DTEND;VALUE=DATE:20261223"))],
        WORK.url: [("h3", vevent("3", "Standup", "DTSTART:20261222T160000Z", "DTEND:20261222T161500Z",
                                 "DESCRIPTION:Discuss dentist plan\r\n"))],
    }
    c = FakeClient([PERS, WORK], data)
    s = svc(c, tz="America/Denver")
    await s.refresh()
    start = datetime(2026, 12, 22, tzinfo=DEN)
    end = start + timedelta(days=1)
    evs = await s.find_events(start, end)
    assert [e.summary for e in evs] == ["Holiday", "Standup", "Dentist"]
    assert {e.calendar for e in evs} == {"Personal Stuff", "Work"}
    assert evs[0].all_day

    evs = await s.find_events(start, end, query="DENTIST")
    assert [e.summary for e in evs] == ["Standup", "Dentist"]  # description match + summary
    assert [e.summary for e in await s.find_events(start, end, query="main st")] == ["Dentist"]

    c.queries.clear()
    evs = await s.find_events(start, end, calendar="work")
    assert c.queries == ["Work"] and [e.summary for e in evs] == ["Standup"]
    with pytest.raises(CalDAVError):
        await s.find_events(start, end, calendar="nope")


def new_event():
    return NewEvent("Dentist", datetime(2026, 12, 22, 15, tzinfo=DEN),
                    datetime(2026, 12, 22, 16, tzinfo=DEN), tzid="America/Denver",
                    created_by="@a:b")


async def test_create_ok():
    c = FakeClient([PERS])
    s = svc(c)
    await s.refresh()
    href = await s.create(new_event(), PERS)
    uid = c.puts[0][1]
    assert uid.endswith("@calendaragent") and href == f"{PERS.url}{uid}.ics"
    assert f"UID:{uid}" in c.puts[0][2] and "SUMMARY:Dentist" in c.puts[0][2]


async def test_create_with_uid_is_idempotent_on_412():
    c = FakeClient([PERS], put_errors=[CalDAVError("exists", 412)])
    s = svc(c)
    await s.refresh()
    href = await s.create(new_event(), PERS, uid="fixed@calendaragent")
    assert href == f"{PERS.url}fixed%40calendaragent.ics" and len(c.puts) == 1
    assert c.puts[0][1] == "fixed@calendaragent" and "UID:fixed@calendaragent" in c.puts[0][2]
    c = FakeClient([PERS], put_errors=[CalDAVError("denied", 403)])
    s = svc(c)
    await s.refresh()
    with pytest.raises(CalDAVError):
        await s.create(new_event(), PERS, uid="fixed@calendaragent")


async def test_find_events_runs_parse_in_executor():
    import threading
    import calendarbot.service as sv
    seen = []
    orig = sv.ical.parse_events

    def spy(*a, **k):
        seen.append(threading.current_thread())
        return orig(*a, **k)
    sv.ical.parse_events = spy
    try:
        c = FakeClient([PERS], data={PERS.url: [("h", vevent("u", "S", "DTSTART:20261222T150000Z",
                                                              "DTEND:20261222T160000Z"))]})
        s = svc(c)
        await s.refresh()
        await s.find_events(datetime(2026, 12, 1, tzinfo=DEN), datetime(2027, 1, 1, tzinfo=DEN))
    finally:
        sv.ical.parse_events = orig
    assert seen and seen[0] is not threading.main_thread()


async def test_create_412_retries_once_with_new_uid():
    c = FakeClient([PERS], put_errors=[CalDAVError("exists", 412)])
    s = svc(c)
    await s.refresh()
    await s.create(new_event(), PERS)
    assert len(c.puts) == 2 and c.puts[0][1] != c.puts[1][1]

    c = FakeClient([PERS], put_errors=[CalDAVError("exists", 412), CalDAVError("exists", 412)])
    s = svc(c)
    await s.refresh()
    with pytest.raises(CalDAVError):
        await s.create(new_event(), PERS)
    assert len(c.puts) == 2

    c = FakeClient([PERS], put_errors=[CalDAVError("denied", 403)])
    s = svc(c)
    await s.refresh()
    with pytest.raises(CalDAVError):
        await s.create(new_event(), PERS)
    assert len(c.puts) == 1
