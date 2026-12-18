from datetime import date, datetime, timedelta

import pytest

from calendarbot.caldav import CalDAVError, StaleEventError
from calendarbot import ical
from calendarbot.models import Attendee, Calendar, EventChanges, EventRef, NewEvent, Proposal
from calendarbot.service import REGISTRY_SIZE, CalDAVCalendarService, event_id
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


def svc(client, default="", tz="", ro=None):
    return CalDAVCalendarService(client, default, tz, None, read_only_calendars=ro)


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


# ------------------------------------------------------------------ v0.2: registry + apply

RECUR_ICS = vevent("rec-1", "Standup", "DTSTART;TZID=America/Denver:20261222T090000",
                   "DTEND;TZID=America/Denver:20261222T091500", "RRULE:FREQ=DAILY;COUNT=5\r\n")


class EditClient(FakeClient):
    def __init__(self, cals, data=None, resources=None):
        super().__init__(cals, data)
        self.resources = resources or {}  # href -> (ics, etag)
        self.puts_existing, self.deletes, self.gets = [], [], []

    async def get(self, href):
        self.gets.append(href)
        return self.resources[href]

    async def put_existing(self, href, ics, etag):
        self.puts_existing.append((href, ics, etag))
        return '"new"'

    async def delete(self, href, etag):
        self.deletes.append((href, etag))


HREF = f"{PERS.url}rec-1.ics"


async def ready(client):
    s = svc(client, tz="America/Denver")
    await s.refresh()
    return s


async def test_registry_resolve_and_ids():
    c = EditClient([PERS], data={PERS.url: [(HREF, RECUR_ICS)]})
    s = await ready(c)
    evs = await s.find_events(datetime(2026, 12, 22, tzinfo=DEN), datetime(2026, 12, 25, tzinfo=DEN))
    assert len(evs) == 3
    ids = [event_id(e) for e in evs]
    assert len(set(ids)) == 3 and all(len(i) == 10 for i in ids)
    assert ids == [s.event_id(e) for e in evs]
    ref, inst = s.resolve(ids[1])
    assert inst is evs[1] and ref.href == HREF and ref.uid == "rec-1"
    assert ref.occurrence == evs[1].start and ref.recurring and ref.calendar == "Personal Stuff"
    assert s.resolve("0000000000") is None
    assert event_id(evs[0]) == event_id(evs[0])  # deterministic


async def test_registry_is_lru_capped():
    s = await ready(EditClient([PERS]))
    from calendarbot.models import EventInstance
    insts = [EventInstance("u", "x", datetime(2026, 1, 1, tzinfo=DEN) + timedelta(minutes=i),
                           datetime(2026, 1, 1, 1, tzinfo=DEN), href=f"h{i}")
             for i in range(REGISTRY_SIZE + 5)]
    for i in insts:
        s._register(i)
    assert len(s._registry) == REGISTRY_SIZE
    assert s.resolve(event_id(insts[0])) is None and s.resolve(event_id(insts[-1])) is not None


async def test_load_target_snapshot():
    c = EditClient([PERS], data={PERS.url: [(HREF, RECUR_ICS)]}, resources={HREF: (RECUR_ICS, '"v1"')})
    s = await ready(c)
    evs = await s.find_events(datetime(2026, 12, 22, tzinfo=DEN), datetime(2026, 12, 25, tzinfo=DEN))
    ref, inst = s.resolve(event_id(evs[1]))
    snap, ics, etag = await s.load_target(ref, inst)
    assert snap == inst and ics == RECUR_ICS and etag == '"v1"'
    snap, _, _ = await s.load_target(ref)  # no instance: parsed around the occurrence
    assert snap.start == evs[1].start and snap.summary == "Standup"
    with pytest.raises(CalDAVError) as ei:
        await s.load_target(EventRef("Personal Stuff", HREF, "other", evs[1].start, True))
    assert ei.value.status == 404


def edit_proposal(action, **kw):
    ref = EventRef("Personal Stuff", HREF, "rec-1", datetime(2026, 12, 23, 9, tzinfo=DEN), True)
    return Proposal(event=new_event(), calendar=PERS, action=action, target=ref, uid="rec-1",
                    etag='"v1"', **kw)


async def test_apply_create_sets_created_by_and_passes_rrule():
    c = EditClient([PERS])
    s = await ready(c)
    ev = new_event()
    ev.created_by = ""
    ev.rrule, ev.reminders = "FREQ=WEEKLY;COUNT=3", [15]
    href = await s.apply(Proposal(event=ev, calendar=PERS, uid="fixed@calendaragent"), "@who:x")
    ics = c.puts[0][2]
    assert href.endswith("fixed@calendaragent.ics")
    assert "X-MAUBOT-CREATED-BY:@who:x" in ics and "RRULE:FREQ=WEEKLY;COUNT=3" in ics
    assert "TRIGGER:-PT15M" in ics and "UID:fixed@calendaragent" in ics


async def test_apply_update_etag_match():
    c = EditClient([PERS], resources={HREF: (RECUR_ICS, '"v1"')})
    s = await ready(c)
    p = edit_proposal("update", changes=EventChanges(title="Daily sync"))
    assert await s.apply(p, "@who:x") == HREF
    href, ics, etag = c.puts_existing[0]
    assert href == HREF and etag == '"v1"'
    assert "SUMMARY:Daily sync" in ics and "SEQUENCE:1" in ics
    assert "X-MAUBOT-CREATED-BY" not in ics


async def test_apply_update_etag_mismatch_is_412():
    c = EditClient([PERS], resources={HREF: (RECUR_ICS, '"v2"')})
    s = await ready(c)
    with pytest.raises(CalDAVError) as ei:
        await s.apply(edit_proposal("update", changes=EventChanges(title="x")), "@w:x")
    assert ei.value.status == 412 and not c.puts_existing


async def test_apply_server_412_propagates():
    class Strict(EditClient):
        async def put_existing(self, href, ics, etag):
            raise CalDAVError("precondition", 412)
    c = Strict([PERS], resources={HREF: (RECUR_ICS, '"v1"')})
    s = await ready(c)
    with pytest.raises(CalDAVError) as ei:
        await s.apply(edit_proposal("update", changes=EventChanges(title="x")), "@w:x")
    assert ei.value.status == 412


async def test_apply_delete_series():
    c = EditClient([PERS], resources={HREF: (RECUR_ICS, '"v1"')})
    s = await ready(c)
    await s.apply(edit_proposal("delete", scope="series"), "@w:x")
    assert c.deletes == [(HREF, '"v1"')] and not c.puts_existing


async def test_apply_delete_occurrence_adds_exdate():
    c = EditClient([PERS], resources={HREF: (RECUR_ICS, '"v1"')})
    s = await ready(c)
    await s.apply(edit_proposal("delete", scope="occurrence"), "@w:x")
    _, ics, etag = c.puts_existing[0]
    assert "EXDATE;TZID=America/Denver:20261223T090000" in ics and etag == '"v1"' and not c.deletes
    c = EditClient([PERS], resources={HREF: (RECUR_ICS, '"other"')})
    s = await ready(c)
    with pytest.raises(CalDAVError) as ei:
        await s.apply(edit_proposal("delete", scope="occurrence"), "@w:x")
    assert ei.value.status == 412


async def test_apply_bad_edit_is_caldav_error():
    c = EditClient([PERS], resources={HREF: (RECUR_ICS, '"v1"')})
    s = await ready(c)
    p = edit_proposal("update", changes=EventChanges(title="x"))
    p.target.uid = "missing"
    with pytest.raises(CalDAVError) as ei:
        await s.apply(p, "@w:x")
    assert ei.value.status is None


# ------------------------------------------------------------------ data-safety (D3, D5, D6)

OVR_ICS = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
           "BEGIN:VEVENT\r\nUID:rec-1\r\nDTSTART;TZID=America/Denver:20261222T090000\r\n"
           "DTEND;TZID=America/Denver:20261222T091500\r\nRRULE:FREQ=DAILY;COUNT=5\r\n"
           "SUMMARY:Standup\r\nEND:VEVENT\r\n"
           "BEGIN:VEVENT\r\nUID:rec-1\r\nRECURRENCE-ID;TZID=America/Denver:20261223T090000\r\n"
           "DTSTART;TZID=America/Denver:20261228T140000\r\nDTEND;TZID=America/Denver:20261228T141500\r\n"
           "SUMMARY:Standup moved\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
WIN = (datetime(2026, 12, 20, tzinfo=DEN), datetime(2027, 1, 5, tzinfo=DEN))


async def test_override_registered_by_recurrence_id():
    c = EditClient([PERS], data={PERS.url: [(HREF, OVR_ICS)]}, resources={HREF: (OVR_ICS, '"v1"')})
    s = await ready(c)
    evs = await s.find_events(*WIN)
    ov = next(e for e in evs if e.override)
    ref, inst = s.resolve(event_id(ov))
    assert ref.occurrence == datetime(2026, 12, 23, 9, tzinfo=DEN) and inst is ov
    # the override's id is stable and different from every regular occurrence's
    assert len({event_id(e) for e in evs}) == len(evs)
    snap, _, _ = await s.load_target(ref, inst)
    assert snap.override and snap.summary == "Standup moved"
    # deleting that occurrence removes the override and excludes the ORIGINAL slot
    p = Proposal(event=new_event(), calendar=PERS, action="delete", target=ref, uid="rec-1",
                 etag='"v1"', scope="occurrence")
    await s.apply(p, "@w:x")
    out = c.puts_existing[0][1]
    assert "EXDATE;TZID=America/Denver:20261223T090000" in out and "Standup moved" not in out


async def test_load_target_parses_fresh_and_detects_change():
    c = EditClient([PERS], data={PERS.url: [(HREF, RECUR_ICS)]}, resources={HREF: (RECUR_ICS, '"v1"')})
    s = await ready(c)
    evs = await s.find_events(datetime(2026, 12, 22, tzinfo=DEN), datetime(2026, 12, 25, tzinfo=DEN))
    ref, inst = s.resolve(event_id(evs[1]))
    # the server copy was retitled since the listing
    changed = RECUR_ICS.replace("SUMMARY:Standup", "SUMMARY:Renamed")
    c.resources[HREF] = (changed, '"v2"')
    with pytest.raises(StaleEventError):
        await s.load_target(ref, inst)
    # moved on the server
    moved = RECUR_ICS.replace("T090000", "T100000").replace("T091500", "T101500")
    c.resources[HREF] = (moved, '"v3"')
    with pytest.raises(StaleEventError):
        await s.load_target(ref, inst)
    # without a registry instance, the snapshot is the fresh parse
    c.resources[HREF] = (changed, '"v2"')
    snap, _, _ = await s.load_target(ref)
    assert snap.summary == "Renamed"


async def test_weak_or_missing_etag_rechecks_body_hash():
    for etag in (None, 'W/"w1"'):
        c = EditClient([PERS], resources={HREF: (RECUR_ICS, etag)})
        s = await ready(c)
        good = edit_proposal("update", changes=EventChanges(title="x"))
        good.etag, good.ics_hash = etag, ical.ics_digest(RECUR_ICS) if etag is None else None
        if etag is not None:
            good.ics_hash = ical.ics_digest(RECUR_ICS)
            c.resources[HREF] = (RECUR_ICS, 'W/"w2"')  # new weak etag, same body: strings differ
            with pytest.raises(CalDAVError) as ei:
                await s.apply(good, "@w:x")
            assert ei.value.status == 412
            continue
        assert await s.apply(good, "@w:x") == HREF
        # body changed since the proposal
        c.resources[HREF] = (RECUR_ICS.replace("Standup", "Other"), None)
        for action, scope in (("update", "series"), ("delete", "series"), ("delete", "occurrence")):
            p = edit_proposal(action, scope=scope,
                              **({"changes": EventChanges(title="y")} if action == "update" else {}))
            p.etag, p.ics_hash = None, ical.ics_digest(RECUR_ICS)
            with pytest.raises(CalDAVError) as ei:
                await s.apply(p, "@w:x")
            assert ei.value.status == 412
        assert len(c.puts_existing) == 1 and not c.deletes


async def test_weak_etag_unchanged_body_deletes():
    c = EditClient([PERS], resources={HREF: (RECUR_ICS, None)})
    s = await ready(c)
    p = edit_proposal("delete", scope="series")
    p.etag, p.ics_hash = None, ical.ics_digest(RECUR_ICS)
    await s.apply(p, "@w:x")
    assert c.deletes == [(HREF, None)]


# ------------------------------------------------------------------ v0.3: organizer

class OrgClient(FakeClient):
    def __init__(self, *a, addr=None, **kw):
        super().__init__(*a, **kw)
        self.addr = addr

    async def organizer_address(self):
        return self.addr


async def test_organizer_config_overrides_discovery():
    s = CalDAVCalendarService(OrgClient([PERS], addr="srv@x.org"), "", "", None,
                              organizer_email=" Me@Example.COM ", organizer_name="Me")
    await s.refresh()
    assert s.organizer == Attendee("me@example.com", "Me")


async def test_organizer_discovered_or_none():
    s = CalDAVCalendarService(OrgClient([PERS], addr="Srv@X.org"), "", "", None)
    await s.refresh()
    assert s.organizer == Attendee("srv@x.org", "")
    s = CalDAVCalendarService(OrgClient([PERS], addr=None), "", "", None)
    await s.refresh()
    assert s.organizer is None
    s = svc(FakeClient([PERS]))  # client without organizer_address at all
    await s.refresh()
    assert s.organizer is None


async def test_apply_create_with_attendees_writes_organizer():
    c = OrgClient([PERS])
    s = CalDAVCalendarService(c, "", "", None, organizer_email="me@x.org")
    await s.refresh()
    ev = NewEvent("T", datetime(2026, 12, 22, 9, tzinfo=DEN), datetime(2026, 12, 22, 10, tzinfo=DEN),
                  tzid="America/Denver", attendees=[Attendee("b@x.org")])
    await s.apply(Proposal(event=ev, calendar=PERS, uid="u1"), "@a:x")
    ics = c.puts[0][2].replace("\r\n ", "")
    assert "ORGANIZER:mailto:me@x.org" in ics and "mailto:b@x.org" in ics


class OrgsClient(FakeClient):
    def __init__(self, *a, addrs=(), **kw):
        super().__init__(*a, **kw)
        self.addrs = list(addrs)

    async def organizer_addresses(self):
        return self.addrs


async def test_organizer_verified_flag_and_warning():
    class Log:
        def __init__(self):
            self.warnings = []

        def warning(self, m, *a):
            self.warnings.append(m % a)

        def info(self, *a):
            pass

        debug = info
    # discovered -> verified
    s = CalDAVCalendarService(OrgsClient([PERS], addrs=["srv@x.org"]), "", "", None)
    await s.refresh()
    assert s.organizer.email == "srv@x.org" and s.organizer_verified is True
    # configured and listed
    s = CalDAVCalendarService(OrgsClient([PERS], addrs=["a@x.org", "me@x.org"]), "", "", None,
                              organizer_email="ME@x.org")
    await s.refresh()
    assert s.organizer_verified is True
    # configured, server lists others -> warning, still used
    log = Log()
    s = CalDAVCalendarService(OrgsClient([PERS], addrs=["a@x.org"]), "", "", log,
                              organizer_email="me@x.org")
    await s.refresh()
    assert s.organizer.email == "me@x.org" and s.organizer_verified is False
    assert any("invitations may not be sent" in w for w in log.warnings)
    # configured, nothing discovered -> unverified, no warning
    log = Log()
    s = CalDAVCalendarService(OrgsClient([PERS], addrs=[]), "", "", log, organizer_email="me@x.org")
    await s.refresh()
    assert s.organizer_verified is False and not log.warnings


async def test_organizer_addresses_set_includes_all_and_config():
    s = CalDAVCalendarService(OrgsClient([PERS], addrs=["A@x.org", "b@x.org"]), "", "", None,
                              organizer_email="me@x.org")
    await s.refresh()
    assert s.organizer_addresses == {"a@x.org", "b@x.org", "me@x.org"}


# ------------------------------------------------------------------ v0.4 read-only

async def test_default_selection_skips_read_only(caplog):
    s = svc(FakeClient([WORK, PERS]), default="work", ro=["Work"])
    await s.refresh()
    assert s.default_calendar() is PERS
    s = svc(FakeClient([WORK, PERS]), ro=["work"])  # blank default, first is read-only
    await s.refresh()
    assert s.default_calendar() is PERS
    s = svc(FakeClient([WORK, PERS]), ro=["Work", "personal"])  # all read-only: keep a default
    await s.refresh()
    assert s.default_calendar() is WORK and s.ready
    with pytest.raises(CalDAVError):
        await s.create(new_event(), WORK)
    with caplog.at_level("WARNING"):
        s = CalDAVCalendarService(FakeClient([WORK, PERS]), "", "", None, read_only_calendars=["nope"])
        await s.refresh()
    assert "nope" in caplog.text


async def test_is_read_only_by_name_and_slug():
    s = svc(FakeClient([WORK, PERS]), ro=["WORK", "personal"])
    await s.refresh()
    assert s.is_read_only(WORK) and s.is_read_only(PERS)  # name; slug
    s = svc(FakeClient([WORK, PERS]), ro=["Personal Stuff"])
    await s.refresh()
    assert s.is_read_only(PERS) and not s.is_read_only(WORK)
    s = svc(FakeClient([WORK, PERS]))
    await s.refresh()
    assert not s.is_read_only(WORK)


async def test_apply_refuses_read_only_calendar():
    c = EditClient([PERS, WORK])
    s = svc(c, tz="America/Denver", ro=["Work"])
    await s.refresh()
    with pytest.raises(CalDAVError, match="read-only"):
        await s.apply(Proposal(event=new_event(), calendar=WORK, uid="u@x"), "@w:x")
    ref = EventRef("Work", f"{WORK.url}e.ics", "e", None, False)
    with pytest.raises(CalDAVError, match="read-only"):
        await s.apply(Proposal(event=new_event(), calendar=PERS, action="delete", target=ref,
                               uid="e", etag='"v1"'), "@w:x")
    assert not c.puts and not c.deletes and not c.gets
    # config changed after the proposal was made
    s.read_only_names = ["Personal Stuff"]
    with pytest.raises(CalDAVError, match="read-only"):
        await s.apply(Proposal(event=new_event(), calendar=PERS, uid="u@x"), "@w:x")


WORK_DUP = Calendar("https://x/user/work2/", "Work", "Asia/Tokyo")


async def test_calendar_for_href_longest_prefix():
    inner = Calendar("https://x/user/work/sub/", "Sub")
    s = svc(FakeClient([WORK, PERS, inner]))
    await s.refresh()
    assert s.calendar_for_href(f"{WORK.url}e.ics") is WORK
    assert s.calendar_for_href(f"{inner.url}e.ics") is inner
    assert s.calendar_for_href("/user/personal/e.ics") is PERS
    assert s.calendar_for_href("https://x/user/workshop/e.ics") is None
    assert s.calendar_for_href("https://other/user/work/e.ics") is None
    assert s.calendar_for_href("") is None


async def test_apply_uses_href_calendar_for_read_only_and_fails_closed():
    c = EditClient([WORK, WORK_DUP, PERS])
    s = svc(c, tz="America/Denver", ro=["work2"])  # slug of the second "Work"
    await s.refresh()
    assert s.is_read_only(WORK_DUP) and not s.is_read_only(WORK)
    for action in ("update", "delete"):
        ref = EventRef("Work", f"{WORK_DUP.url}e.ics", "e", None, False)  # name says Work
        p = Proposal(event=new_event(), calendar=WORK, action=action, target=ref, uid="e",
                     etag='"v1"', changes=EventChanges(title="x") if action == "update" else None)
        with pytest.raises(CalDAVError, match="read-only"):
            await s.apply(p, "@w:x")
        ref = EventRef("Personal Stuff", "https://nowhere/zz/e.ics", "e", None, False)
        p = Proposal(event=new_event(), calendar=PERS, action=action, target=ref, uid="e",
                     etag='"v1"', changes=EventChanges(title="x") if action == "update" else None)
        with pytest.raises(CalDAVError, match="can't tell which calendar"):
            await s.apply(p, "@w:x")
    assert not c.puts_existing and not c.deletes and not c.gets


class BadCalClient(FakeClient):
    def __init__(self, cals, bad, **kw):
        super().__init__(cals, **kw)
        self.bad = bad

    async def query(self, cal, start, end):
        if cal.name in self.bad:
            raise CalDAVError("boom", 500)
        return await super().query(cal, start, end)


async def test_find_events_partial_failure(caplog):
    ics = vevent("a1", "Lunch", "DTSTART:20261222T120000Z", "DTEND:20261222T130000Z")
    c = BadCalClient([WORK, PERS], {"Work"}, data={PERS.url: [(f"{PERS.url}a1.ics", ics)]})
    s = await ready(c)
    a, b = datetime(2026, 12, 22, tzinfo=DEN), datetime(2026, 12, 23, tzinfo=DEN)
    with caplog.at_level("WARNING"):
        out = await s.find_events(a, b)
    assert [e.summary for e in out] == ["Lunch"] and out[0].calendar_url == PERS.url
    assert "Work" in caplog.text
    with pytest.raises(CalDAVError):  # specific calendar requested and it failed
        await s.find_events(a, b, calendar="Work")
    s = await ready(BadCalClient([WORK, PERS], {"Work", "Personal Stuff"}))
    with pytest.raises(CalDAVError):  # all failed
        await s.find_events(a, b)
