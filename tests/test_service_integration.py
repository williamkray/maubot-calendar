"""Service-level integration test against Radicale (docker compose -f docker-compose.test.yml up -d)."""
import aiohttp
import pytest
from datetime import date, datetime, timedelta

from calendarbot.caldav import CalDAVClient
from calendarbot.models import NewEvent
from calendarbot.service import CalDAVCalendarService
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
