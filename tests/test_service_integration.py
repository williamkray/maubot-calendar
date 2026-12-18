"""Service-level integration test against Radicale (docker compose -f docker-compose.test.yml up -d)."""
import aiohttp
import pytest
from datetime import date, datetime, timedelta

from calendarbot.caldav import CalDAVClient, CalDAVError
from calendarbot.models import Attendee, EventChanges, NewEvent, Proposal
from calendarbot.service import CalDAVCalendarService, calendar_slug, event_id
from calendarbot.tz import get_tz

from .test_caldav_integration import AUTH, http, cal_url  # noqa: F401  (fixtures)

pytestmark = pytest.mark.integration

TOK = get_tz("Asia/Tokyo")
DEN = get_tz("America/Denver")


async def test_create_and_find_roundtrip(http, cal_url):  # noqa: F811
    service = CalDAVCalendarService(CalDAVClient(http, cal_url, "test", "test"), "", "", None)
    await service.refresh()
    cal = service.default_calendar()
    assert service.tz_name in ("America/Denver", "UTC")

    timed = NewEvent("Tokyo meeting", datetime(2027, 3, 9, 10, 0, tzinfo=TOK),
                     datetime(2027, 3, 9, 11, 30, tzinfo=TOK), tzid="Asia/Tokyo",
                     location="Shibuya", created_by="@t:example.org")
    allday = NewEvent("Day off", date(2027, 3, 10), date(2027, 3, 11), all_day=True)
    href_t = await service.create(timed, cal)
    await service.create(allday, cal)

    start = datetime(2027, 3, 8, tzinfo=DEN)
    events = await service.find_events(start, start + timedelta(days=4))
    by_title = {e.summary: e for e in events}
    assert set(by_title) == {"Tokyo meeting", "Day off"}
    t = by_title["Tokyo meeting"]
    assert t.start == datetime(2027, 3, 9, 10, tzinfo=TOK) and t.end == datetime(2027, 3, 9, 11, 30, tzinfo=TOK)
    assert t.location == "Shibuya" and not t.all_day
    d = by_title["Day off"]
    assert d.all_day and d.start == date(2027, 3, 10) and d.end == date(2027, 3, 11)
    assert [e.summary for e in events] == ["Tokyo meeting", "Day off"]

    async with http.get(href_t, auth=AUTH) as r:
        assert r.status == 200
        raw = await r.text()
    assert "BEGIN:VTIMEZONE" in raw and "TZID:Asia/Tokyo" in raw
    assert "DTSTART;TZID=Asia/Tokyo:20270309T100000" in raw
    assert "X-MAUBOT-CREATED-BY:@t:example.org" in raw


async def _service(http, cal_url):
    service = CalDAVCalendarService(CalDAVClient(http, cal_url, "test", "test"), "",
                                    "America/Denver", None)
    await service.refresh()
    return service


def _weekly(title="Standup"):
    return NewEvent(title, datetime(2027, 3, 2, 15, 0, tzinfo=DEN), datetime(2027, 3, 2, 15, 30, tzinfo=DEN),
                    tzid="America/Denver", rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4", reminders=[15])


WINDOW = (datetime(2027, 3, 1, tzinfo=DEN), datetime(2027, 4, 1, tzinfo=DEN))


async def _target(service, eid, scope="series", **kw):
    ref, inst = service.resolve(eid)
    snap, _ics, etag = await service.load_target(ref, inst)
    return Proposal(event=NewEvent(snap.summary, snap.start, snap.end), calendar=service.default_calendar(),
                    uid=ref.uid, target=ref, before=snap, etag=etag, scope=scope, **kw)


async def test_recurring_edit_delete_lifecycle(http, cal_url):  # noqa: F811
    service = await _service(http, cal_url)
    cal = service.default_calendar()
    href = await service.apply(Proposal(event=_weekly(), calendar=cal, uid="weekly-it@calendaragent"),
                               "@t:example.org")
    async with http.get(href, auth=AUTH) as r:
        raw = await r.text()
    assert "RRULE:FREQ=WEEKLY;BYDAY=TU;COUNT=4" in raw and "TRIGGER:-PT15M" in raw
    assert "X-MAUBOT-CREATED-BY:@t:example.org" in raw

    evs = await service.find_events(*WINDOW)
    assert [e.start.date().isoformat() for e in evs] == ["2027-03-02", "2027-03-09", "2027-03-16", "2027-03-23"]
    assert all(e.recurring and e.rrule.startswith("FREQ=WEEKLY") for e in evs)

    # update: retitle and change the time of day 15:00 -> 16:00 from the 2nd occurrence
    # (2027-03-09); the whole series changes, but its dates and past occurrences stay
    days_before = [e.start.date() for e in evs]
    occ = evs[1]
    assert occ.start.date().isoformat() == "2027-03-09"
    ch = EventChanges(title="Team sync", shift=timedelta(hours=1))
    p = await _target(service, event_id(occ), action="update", changes=ch)
    await service.apply(p, "@t:example.org")
    evs = await service.find_events(*WINDOW)
    assert [e.start.date() for e in evs] == days_before  # nothing lost, incl. past occurrences
    assert len(evs) == 4 and {e.summary for e in evs} == {"Team sync"}
    assert all(e.start.astimezone(DEN).hour == 16 and e.end.astimezone(DEN).minute == 30 for e in evs)
    async with http.get(href, auth=AUTH) as r:
        raw = await r.text()
    assert "X-MAUBOT-CREATED-BY:@t:example.org" in raw and "TRIGGER:-PT15M" in raw

    # delete one occurrence
    victim = evs[1]
    p = await _target(service, event_id(victim), scope="occurrence", action="delete")
    await service.apply(p, "@t:example.org")
    evs = await service.find_events(*WINDOW)
    assert [e.start for e in evs if e.start == victim.start] == [] and len(evs) == 3

    # delete the series
    p = await _target(service, event_id(evs[0]), scope="series", action="delete")
    await service.apply(p, "@t:example.org")
    assert await service.find_events(*WINDOW) == []


async def test_stale_etag_update_is_412(http, cal_url):  # noqa: F811
    service = await _service(http, cal_url)
    await service.apply(Proposal(event=_weekly("Stale"), calendar=service.default_calendar(),
                                 uid="stale-it@calendaragent"), "@t:example.org")
    evs = await service.find_events(*WINDOW)
    stale = await _target(service, event_id(evs[0]), action="update", changes=EventChanges(title="A"))
    fresh = await _target(service, event_id(evs[0]), action="update", changes=EventChanges(title="B"))
    await service.apply(fresh, "@t:example.org")
    with pytest.raises(CalDAVError) as ei:
        await service.apply(stale, "@t:example.org")
    assert ei.value.status == 412
    assert {e.summary for e in await service.find_events(*WINDOW)} == {"B"}


async def test_organizer_discovery_does_not_raise(http, cal_url):  # noqa: F811
    addr = await CalDAVClient(http, cal_url, "test", "test").organizer_address()
    assert addr is None or "@" in addr  # Radicale may not support calendar-user-address-set


async def test_attendees_create_update_roundtrip(http, cal_url):  # noqa: F811
    service = CalDAVCalendarService(CalDAVClient(http, cal_url, "test", "test"), "",
                                    "America/Denver", None, organizer_email="Me@Example.com",
                                    organizer_name="Me")
    await service.refresh()
    assert service.organizer == Attendee("me@example.com", "Me")
    cal = service.default_calendar()
    ev = NewEvent("Invite test", datetime(2027, 3, 2, 15, 0, tzinfo=DEN),
                  datetime(2027, 3, 2, 16, 0, tzinfo=DEN), tzid="America/Denver",
                  attendees=[Attendee("bob@example.com", "Bob, B."), Attendee("c@example.com")])
    href = await service.apply(Proposal(event=ev, calendar=cal, uid="att-it@calendaragent"),
                               "@t:example.org")
    async with http.get(href, auth=AUTH) as r:
        raw = await r.text()
    assert "mailto:me@example.com" in raw and "ORGANIZER" in raw
    evs = await service.find_events(*WINDOW)
    assert [e.attendees for e in evs] == [["bob@example.com", "c@example.com"]]

    p = await _target(service, event_id(evs[0]), action="update", changes=EventChanges(
        add_attendees=[Attendee("d@example.com"), Attendee("BOB@example.com")],
        remove_attendees=["c@example.com"]))
    await service.apply(p, "@t:example.org")
    evs = await service.find_events(*WINDOW)
    assert evs[0].attendees == ["bob@example.com", "d@example.com"]

    p = await _target(service, event_id(evs[0]), action="update", changes=EventChanges(
        remove_attendees=["bob@example.com", "d@example.com"]))
    await service.apply(p, "@t:example.org")
    evs = await service.find_events(*WINDOW)
    assert evs[0].attendees == []
    async with http.get(href, auth=AUTH) as r:
        assert "ORGANIZER" in await r.text()  # kept so the server can send cancellations
    p = await _target(service, event_id(evs[0]), scope="series", action="delete")
    await service.apply(p, "@t:example.org")


async def test_read_only_calendar_and_cross_calendar_find(http, cal_url):  # noqa: F811
    import uuid
    from .test_caldav_integration import BASE, MKCALENDAR
    url2 = f"{BASE}test/{uuid.uuid4().hex}/"
    hdr = {"Content-Type": "application/xml; charset=utf-8"}
    slim = MKCALENDAR.split("<C:calendar-timezone>")[0] + "</prop></set></C:mkcalendar>"
    async with http.request("MKCALENDAR", url2, data=slim.encode(), auth=AUTH, headers=hdr) as r:
        assert r.status == 201
    try:
        slug1, slug2 = cal_url.rstrip("/").rsplit("/", 1)[-1], url2.rstrip("/").rsplit("/", 1)[-1]
        mk = lambda ro: CalDAVCalendarService(  # noqa: E731
            CalDAVClient(http, f"{BASE}test/", "test", "test"), "", "America/Denver", None,
            read_only_calendars=ro)
        seed = mk([])
        await seed.refresh()
        cals = {calendar_slug(c): c for c in seed.calendars()}
        ev = NewEvent("Shared slot", datetime(2027, 5, 4, 10, tzinfo=DEN),
                      datetime(2027, 5, 4, 11, tzinfo=DEN), tzid="America/Denver")
        await seed.create(ev, cals[slug2])

        service = mk([slug2])
        await service.refresh()
        ro = cals[slug2]
        assert service.is_read_only(ro) and not service.is_read_only(cals[slug1])
        # reads work, across calendars
        found = await service.find_events(datetime(2027, 5, 4, tzinfo=DEN), datetime(2027, 5, 5, tzinfo=DEN))
        assert [e.summary for e in found] == ["Shared slot"] and found[0].calendar == ro.name
        # writes to it are refused, and nothing is created
        with pytest.raises(CalDAVError, match="read-only"):
            await service.apply(Proposal(event=ev, calendar=ro, uid="x@calendaragent"), "@t:x")
        assert len(await service.find_events(datetime(2027, 5, 4, tzinfo=DEN),
                                             datetime(2027, 5, 5, tzinfo=DEN))) == 1
        await service.apply(Proposal(event=ev, calendar=cals[slug1], uid="y@calendaragent"), "@t:x")
    finally:
        async with http.request("DELETE", url2, auth=AUTH) as r:
            assert r.status in (200, 204)
