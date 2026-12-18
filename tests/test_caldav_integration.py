"""Integration tests against Radicale: docker compose -f docker-compose.test.yml up -d"""
import os
import uuid
from datetime import datetime, timezone

import aiohttp
import pytest

from calendarbot.caldav import CalDAVClient, CalDAVError

pytestmark = pytest.mark.integration

BASE = os.environ.get("RADICALE_URL", "http://127.0.0.1:5232").rstrip("/") + "/"
AUTH = aiohttp.BasicAuth("test", "test")

MKCALENDAR = """<?xml version="1.0" encoding="utf-8"?>
<C:mkcalendar xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">
<set><prop>
<displayname>Integration Test</displayname>
<resourcetype><collection/><C:calendar/></resourcetype>
<C:supported-calendar-component-set><C:comp name="VEVENT"/></C:supported-calendar-component-set>
<C:calendar-timezone>BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//test//EN
BEGIN:VTIMEZONE
TZID:America/Denver
BEGIN:STANDARD
DTSTART:19701101T020000
TZOFFSETFROM:-0600
TZOFFSETTO:-0700
RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:19700308T020000
TZOFFSETFROM:-0700
TZOFFSETTO:-0600
RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU
END:DAYLIGHT
END:VTIMEZONE
END:VCALENDAR
</C:calendar-timezone>
</prop></set>
</C:mkcalendar>"""

ICS = """BEGIN:VCALENDAR\r
VERSION:2.0\r
PRODID:-//test//EN\r
BEGIN:VEVENT\r
UID:{uid}\r
DTSTAMP:20261217T000000Z\r
DTSTART:20270105T150000Z\r
DTEND:20270105T160000Z\r
SUMMARY:Integration dentist\r
END:VEVENT\r
END:VCALENDAR\r
"""


@pytest.fixture
async def http():
    async with aiohttp.ClientSession() as s:
        try:
            async with s.request("PROPFIND", BASE, auth=AUTH, headers={"Depth": "0"},
                                 timeout=aiohttp.ClientTimeout(total=3)) as r:
                if r.status in (401, 403):
                    pytest.skip(f"Radicale at {BASE} rejected test/test credentials")
        except (aiohttp.ClientError, TimeoutError) as e:
            pytest.skip(f"Radicale not reachable at {BASE}: {e}")
        yield s


@pytest.fixture
async def cal_url(http):
    url = f"{BASE}test/{uuid.uuid4().hex}/"
    hdr = {"Content-Type": "application/xml; charset=utf-8"}
    async with http.request("MKCALENDAR", url, data=MKCALENDAR.encode(), auth=AUTH,
                            headers=hdr) as r:
        status, text = r.status, await r.text()
    if status != 201:
        # Server rejected the calendar-timezone property: retry without it.
        slim = MKCALENDAR.split("<C:calendar-timezone>")[0] + "</prop></set></C:mkcalendar>"
        async with http.request("MKCALENDAR", url, data=slim.encode(), auth=AUTH,
                                headers=hdr) as r2:
            assert r2.status == 201, f"{status} {text} / {r2.status}"
    yield url
    async with http.request("DELETE", url, auth=AUTH) as r:
        assert r.status in (200, 204)


def client(http, url):
    return CalDAVClient(http, url, "test", "test")


async def test_discover_from_all_entry_points(http, cal_url):
    for entry in (BASE, f"{BASE}test/", cal_url):
        cals = await client(http, entry).discover()
        match = [c for c in cals if c.url == cal_url]
        assert len(match) == 1, (entry, cals)
        assert match[0].name == "Integration Test"
    # tz is None only when ical.parse_vtimezone_tzid isn't available / can't resolve it
    assert match[0].tz in (None, "America/Denver")


async def test_put_query_conflict_cleanup(http, cal_url):
    c = client(http, cal_url)
    cal = (await c.discover())[0]
    uid = uuid.uuid4().hex
    href = await c.put(cal, uid, ICS.format(uid=uid))
    assert href == f"{cal_url}{uid}.ics"

    hit = await c.query(cal, datetime(2027, 1, 5, tzinfo=timezone.utc),
                        datetime(2027, 1, 6, tzinfo=timezone.utc))
    assert len(hit) == 1
    assert hit[0][0] == href
    assert f"UID:{uid}" in hit[0][1] and "Integration dentist" in hit[0][1]

    miss = await c.query(cal, datetime(2027, 2, 1, tzinfo=timezone.utc),
                         datetime(2027, 2, 2, tzinfo=timezone.utc))
    assert miss == []

    with pytest.raises(CalDAVError) as ei:
        await c.put(cal, uid, ICS.format(uid=uid))
    assert ei.value.status == 412


async def test_bad_credentials(http, cal_url):
    with pytest.raises(CalDAVError) as ei:
        await CalDAVClient(http, cal_url, "test", "wrong").discover()
    assert ei.value.status == 401


async def test_missing_calendar_404(http):
    with pytest.raises(CalDAVError) as ei:
        await CalDAVClient(http, f"{BASE}test/{uuid.uuid4().hex}/", "test", "test").discover()
    assert ei.value.status == 404


async def test_get_put_existing_delete_etags(http, cal_url):
    c = client(http, cal_url)
    cal = (await c.discover())[0]
    uid = uuid.uuid4().hex
    href = await c.put(cal, uid, ICS.format(uid=uid))

    ics, etag1 = await c.get(href)
    assert f"UID:{uid}" in ics
    assert etag1

    new = ICS.format(uid=uid).replace("Integration dentist", "Integration dentist v2")
    etag2 = await c.put_existing(href, new, etag1)
    assert etag2 and etag2 != etag1

    with pytest.raises(CalDAVError) as ei:
        await c.put_existing(href, new, etag1)  # stale
    assert ei.value.status == 412

    with pytest.raises(CalDAVError) as ei:
        await c.delete(href, etag1)  # stale
    assert ei.value.status == 412

    ics2, etag3 = await c.get(href)
    assert "v2" in ics2
    await c.delete(href, etag3)
    await c.delete(href, etag3)  # already gone: 404 counts as success

    with pytest.raises(CalDAVError) as ei:
        await c.get(href)
    assert ei.value.status == 404
