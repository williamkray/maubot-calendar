"""Unit tests for calendarbot.caldav: pure helpers plus discovery against a fake session."""
import asyncio
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import aiohttp
import pytest

from calendarbot import caldav
from calendarbot.caldav import (CalDAVClient, CalDAVError, build_propfind_body, build_query_body,
                                format_utc, parse_calendars, parse_multistatus,
                                parse_query_results, resolve_href, same_resource)
from calendarbot.models import Calendar

NS = 'xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:A="http://apple.com/ns/ical/"'

VTZ = ("BEGIN:VCALENDAR\r\nBEGIN:VTIMEZONE\r\nTZID:America/Denver\r\nEND:VTIMEZONE\r\n"
       "END:VCALENDAR\r\n")

# Radicale style: no namespace prefixes on DAV, relative absolute-path hrefs, 404 propstat.
RADICALE_LISTING = f"""<?xml version='1.0' encoding='utf-8'?>
<multistatus xmlns="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:A="http://apple.com/ns/ical/">
<response><href>/test/</href><propstat><prop><resourcetype><collection /><principal /></resourcetype></prop>
<status>HTTP/1.1 200 OK</status></propstat>
<propstat><prop><displayname /><C:supported-calendar-component-set /></prop>
<status>HTTP/1.1 404 Not Found</status></propstat></response>
<response><href>/test/work%20cal/</href><propstat><prop>
<resourcetype><collection /><C:calendar /></resourcetype><displayname>Work</displayname>
<C:supported-calendar-component-set><C:comp name="VEVENT" /><C:comp name="VTODO" /></C:supported-calendar-component-set>
<C:calendar-timezone>{VTZ}</C:calendar-timezone>
</prop><status>HTTP/1.1 200 OK</status></propstat>
<propstat><prop><A:calendar-color /></prop><status>HTTP/1.1 404 Not Found</status></propstat></response>
<response><href>/test/todos/</href><propstat><prop>
<resourcetype><collection /><C:calendar /></resourcetype><displayname>Tasks</displayname>
<C:supported-calendar-component-set><C:comp name="VTODO" /></C:supported-calendar-component-set>
</prop><status>HTTP/1.1 200 OK</status></propstat></response>
</multistatus>"""

# SOGo style: prefixed DAV (D:), full URLs and relative hrefs with encoded chars.
SOGO_LISTING = """<?xml version="1.0" encoding="utf-8"?>
<D:multistatus xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav" xmlns:a="http://apple.com/ns/ical/">
<D:response><D:href>https://dav.example.com/SOGo/dav/jo%40example.com/Calendar/personal/</D:href>
<D:propstat><D:prop><D:resourcetype><D:collection/><C:calendar/></D:resourcetype>
<D:displayname>Personal Calendar</D:displayname><a:calendar-color>#AABBCCFF</a:calendar-color></D:prop>
<D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>
<D:response><D:href>/SOGo/dav/jo%40example.com/Calendar/shared_x</D:href>
<D:propstat><D:prop><D:resourcetype><D:collection/><C:calendar/></D:resourcetype>
<D:displayname></D:displayname></D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat></D:response>
</D:multistatus>"""

# Nextcloud style: relative hrefs, extra props, trashbin-ish non-calendar collection.
NEXTCLOUD_LISTING = """<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:" xmlns:s="http://sabredav.org/ns" xmlns:cal="urn:ietf:params:xml:ns:caldav">
<d:response><d:href>/remote.php/dav/calendars/jo/</d:href><d:propstat><d:prop>
<d:resourcetype><d:collection/></d:resourcetype></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
<d:response><d:href>/remote.php/dav/calendars/jo/personal/</d:href><d:propstat><d:prop>
<d:resourcetype><d:collection/><cal:calendar/></d:resourcetype><d:displayname>Personal</d:displayname>
<cal:supported-calendar-component-set><cal:comp name="VEVENT"/></cal:supported-calendar-component-set>
</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
<d:response><d:href>/remote.php/dav/calendars/jo/trashbin/</d:href><d:propstat><d:prop>
<d:resourcetype><d:collection/><x:deleted-calendar xmlns:x="http://nextcloud.com/ns"/></d:resourcetype>
</d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
</d:multistatus>"""

REPORT_RESULT = """<?xml version="1.0"?>
<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
<d:response><d:href>/test/cal/a%20b.ics</d:href><d:propstat><d:prop>
<d:getetag>"abc"</d:getetag>
<c:calendar-data>BEGIN:VCALENDAR
END:VCALENDAR
</c:calendar-data></d:prop><d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
<d:response><d:href>/test/cal/nodata.ics</d:href><d:propstat><d:prop><d:getetag>"x"</d:getetag></d:prop>
<d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>
</d:multistatus>"""


def test_multistatus_ignores_404_propstat():
    rs = parse_multistatus(RADICALE_LISTING)
    assert [r.href for r in rs] == ["/test/", "/test/work%20cal/", "/test/todos/"]
    assert "{DAV:}displayname" not in rs[0].props
    assert "{DAV:}resourcetype" in rs[0].props
    assert "{http://apple.com/ns/ical/}calendar-color" not in rs[1].props


def test_parse_calendars_radicale(monkeypatch):
    from calendarbot import ical
    monkeypatch.setattr(ical, "parse_vtimezone_tzid", lambda s: None)
    cals = parse_calendars("http://h:5232/test/", parse_multistatus(RADICALE_LISTING))
    assert [c.name for c in cals] == ["Work"]  # VTODO-only and plain collection skipped
    assert cals[0].url == "http://h:5232/test/work%20cal/"
    assert cals[0].tz is None


def test_calendar_tz_uses_ical_parser(monkeypatch):
    from calendarbot import ical
    monkeypatch.setattr(ical, "parse_vtimezone_tzid", lambda s: "America/Denver")
    cals = parse_calendars("http://h/test/", parse_multistatus(RADICALE_LISTING))
    assert cals[0].tz == "America/Denver"


def test_calendar_tz_parser_exception_is_none(monkeypatch):
    from calendarbot import ical

    def boom(s):
        raise RuntimeError("x")
    monkeypatch.setattr(ical, "parse_vtimezone_tzid", boom)
    cals = parse_calendars("http://h/test/", parse_multistatus(RADICALE_LISTING))
    assert cals[0].tz is None


def test_parse_calendars_sogo_full_and_relative_hrefs():
    cals = parse_calendars("https://dav.example.com/SOGo/dav/jo%40example.com/Calendar/",
                           parse_multistatus(SOGO_LISTING))
    assert cals[0].url == "https://dav.example.com/SOGo/dav/jo%40example.com/Calendar/personal/"
    assert cals[0].name == "Personal Calendar"
    assert cals[1].url == "https://dav.example.com/SOGo/dav/jo%40example.com/Calendar/shared_x/"
    assert cals[1].name == "shared_x"  # empty displayname falls back to last segment


def test_parse_calendars_nextcloud():
    cals = parse_calendars("https://nc.example.com/remote.php/dav/calendars/jo/",
                           parse_multistatus(NEXTCLOUD_LISTING))
    assert [(c.name, c.url) for c in cals] == [
        ("Personal", "https://nc.example.com/remote.php/dav/calendars/jo/personal/")]


def test_name_fallback_decodes_segment():
    xml = f'<multistatus {NS}><response><href>/c/my%20cal/</href><propstat><prop>' \
          '<resourcetype><C:calendar/></resourcetype></prop><status>HTTP/1.1 200 OK</status>' \
          '</propstat></response></multistatus>'
    assert parse_calendars("http://h/", parse_multistatus(xml))[0].name == "my cal"


def test_resolve_href_variants():
    base = "https://h.example/dav/user/"
    assert resolve_href(base, "/dav/user/cal/") == "https://h.example/dav/user/cal/"
    assert resolve_href(base, "cal/") == "https://h.example/dav/user/cal/"
    assert resolve_href(base, "https://other.example/x/") == "https://other.example/x/"
    assert resolve_href(base, "/a%20b/") == "https://h.example/a%20b/"
    assert resolve_href(base, "  /x/  ") == "https://h.example/x/"


def test_same_resource():
    assert same_resource("http://h/a%40b/", "http://h/a@b")
    assert not same_resource("http://h/a/", "http://h/b/")


def test_query_results_skip_missing_data_and_resolve():
    out = parse_query_results("http://h:5232/test/cal/", parse_multistatus(REPORT_RESULT))
    assert len(out) == 1
    assert out[0][0] == "http://h:5232/test/cal/a%20b.ics"
    assert "BEGIN:VCALENDAR" in out[0][1]


def test_malformed_xml():
    with pytest.raises(CalDAVError):
        parse_multistatus("<oops")


def test_format_utc():
    assert format_utc(datetime(2026, 12, 22, 15, 0)) == "20261222T150000Z"
    mst = timezone(timedelta(hours=-7))
    assert format_utc(datetime(2026, 12, 22, 15, 0, tzinfo=mst)) == "20261222T220000Z"


def test_query_body():
    body = build_query_body(datetime(2026, 12, 22, tzinfo=timezone.utc),
                            datetime(2026, 12, 23, tzinfo=timezone.utc))
    root = ET.fromstring(body)
    assert root.tag == "{urn:ietf:params:xml:ns:caldav}calendar-query"
    tr = root.find(".//{urn:ietf:params:xml:ns:caldav}time-range")
    assert tr.attrib == {"start": "20261222T000000Z", "end": "20261223T000000Z"}
    names = [c.get("name") for c in root.iter("{urn:ietf:params:xml:ns:caldav}comp-filter")]
    assert names == ["VCALENDAR", "VEVENT"]
    assert root.find(".//{DAV:}getetag") is not None
    assert root.find(".//{urn:ietf:params:xml:ns:caldav}calendar-data") is not None
    assert root.find(".//{urn:ietf:params:xml:ns:caldav}expand") is None
    assert body.startswith(b"<?xml")


def test_propfind_body():
    root = ET.fromstring(build_propfind_body([("DAV:", "resourcetype"),
                                              (caldav.NS_C, "calendar-home-set")]))
    assert root.tag == "{DAV:}propfind"
    assert [c.tag for c in root.find("{DAV:}prop")] == [
        "{DAV:}resourcetype", "{urn:ietf:params:xml:ns:caldav}calendar-home-set"]


# ---- discovery / requests against a fake session ----

class FakeResp:
    def __init__(self, status, text, headers=None):
        self.status, self._text, self.headers = status, text, headers or {}

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class FakeHTTP:
    """Maps (method, url) -> (status, text) or an exception; records calls."""
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        r = self.routes[(method, url)]
        if isinstance(r, Exception):
            raise r
        return FakeResp(*r)


def ms(inner):
    return f'<multistatus {NS}>{inner}</multistatus>'


def resp(href, props):
    return (f'<response><href>{href}</href><propstat><prop>{props}</prop>'
            '<status>HTTP/1.1 200 OK</status></propstat></response>')


ROOT = "http://srv:5232/"


async def test_discover_from_root():
    http = FakeHTTP({
        ("PROPFIND", ROOT): (207, ms(resp("/", "<resourcetype><collection/></resourcetype>"
                                           "<current-user-principal><href>/test/</href>"
                                           "</current-user-principal>"))),
        ("PROPFIND", "http://srv:5232/test/"): (207, RADICALE_LISTING),
    })
    # Principal PROPFIND (depth 0) and home listing (depth 1) share a URL; the fixture has no
    # calendar-home-set on the principal so the principal is used as the home.
    cals = await CalDAVClient(http, ROOT, "u", "p").discover()
    assert [c.name for c in cals] == ["Work"]
    methods = [(m, kw["headers"]["Depth"]) for m, _, kw in http.calls]
    assert methods == [("PROPFIND", "0"), ("PROPFIND", "0"), ("PROPFIND", "1")]


async def test_discover_calendar_url_itself():
    url = "http://srv:5232/test/cal/"
    http = FakeHTTP({("PROPFIND", url): (207, ms(resp(
        "/test/cal/", "<resourcetype><collection/><C:calendar/></resourcetype>"
                      "<displayname>Mine</displayname>")))})
    cals = await CalDAVClient(http, url, "u", "p").discover()
    assert cals == [Calendar(url=url, name="Mine", tz=None)]
    assert len(http.calls) == 1
    kw = http.calls[0][2]
    assert kw["headers"]["Depth"] == "0"
    assert kw["headers"]["Content-Type"] == "application/xml; charset=utf-8"
    assert isinstance(kw["auth"], aiohttp.BasicAuth)


async def test_discover_principal_url_with_home_set():
    principal = "https://dav.example.com/dav/principals/jo/"
    home = "https://dav.example.com/dav/calendars/jo/"
    http = FakeHTTP({
        ("PROPFIND", principal): (207, ms(resp(
            "/dav/principals/jo/", "<resourcetype><collection/><principal/></resourcetype>"
            "<C:calendar-home-set><href>https://dav.example.com/dav/calendars/jo/</href>"
            "</C:calendar-home-set>"))),
        ("PROPFIND", home): (207, ms(
            resp("/dav/calendars/jo/", "<resourcetype><collection/></resourcetype>")
            + resp("work/", "<resourcetype><collection/><C:calendar/></resourcetype>"
                            "<displayname>Work</displayname>"))),
    })
    cals = await CalDAVClient(http, principal, "u", "p").discover()
    assert [c.url for c in cals] == [home + "work/"]


async def test_discover_mixed_status_on_root():
    body = ms('<response><href>/</href>'
              '<propstat><prop><current-user-principal><href>/p/</href></current-user-principal>'
              '</prop><status>HTTP/1.1 200 OK</status></propstat>'
              '<propstat><prop><C:calendar-home-set/><displayname/></prop>'
              '<status>HTTP/1.1 404 Not Found</status></propstat></response>')
    http = FakeHTTP({
        ("PROPFIND", "http://h/"): (207, body),
        ("PROPFIND", "http://h/p/"): (207, ms(resp("/p/", "<C:calendar-home-set>"
                                                          "<href>/cals/</href></C:calendar-home-set>"))),
        ("PROPFIND", "http://h/cals/"): (207, ms(resp(
            "/cals/c1/", "<resourcetype><C:calendar/></resourcetype><displayname>C1</displayname>"))),
    })
    cals = await CalDAVClient(http, "http://h/", "u", "p").discover()
    assert cals[0].url == "http://h/cals/c1/"


@pytest.mark.parametrize("status", [401, 403, 404])
async def test_http_errors(status):
    http = FakeHTTP({("PROPFIND", ROOT): (status, "")})
    with pytest.raises(CalDAVError) as ei:
        await CalDAVClient(http, ROOT, "u", "p").discover()
    assert ei.value.status == status
    assert str(status) in str(ei.value)


async def test_timeout_and_connection_errors():
    for exc in (asyncio.TimeoutError(), aiohttp.ClientConnectionError("refused")):
        http = FakeHTTP({("PROPFIND", ROOT): exc})
        with pytest.raises(CalDAVError) as ei:
            await CalDAVClient(http, ROOT, "u", "p").discover()
        assert ei.value.status is None
        assert ei.value.args[0]


async def test_put_request_and_412():
    cal = Calendar(url="http://h/c/", name="c")
    ok = FakeHTTP({("PUT", "http://h/c/uid-1.ics"): (201, "")})
    href = await CalDAVClient(ok, "http://h/", "u", "p").put(cal, "uid-1", "BEGIN:VCALENDAR")
    assert href == "http://h/c/uid-1.ics"
    h = ok.calls[0][2]["headers"]
    assert h["If-None-Match"] == "*"
    assert h["Content-Type"] == "text/calendar; charset=utf-8"
    assert (await CalDAVClient(FakeHTTP({("PUT", "http://h/c/x.ics"): (204, "")}),
                               "http://h/", "u", "p").put(cal, "x", "d")).endswith("x.ics")
    bad = FakeHTTP({("PUT", "http://h/c/uid-1.ics"): (412, "")})
    with pytest.raises(CalDAVError) as ei:
        await CalDAVClient(bad, "http://h/", "u", "p").put(cal, "uid-1", "x")
    assert ei.value.status == 412


async def test_query_request():
    cal = Calendar(url="http://h/c/", name="c")
    http = FakeHTTP({("REPORT", "http://h/c/"): (207, REPORT_RESULT)})
    out = await CalDAVClient(http, "http://h/", "u", "p").query(
        cal, datetime(2026, 12, 22, tzinfo=timezone.utc), datetime(2026, 12, 23, tzinfo=timezone.utc))
    assert out[0][0] == "http://h/test/cal/a%20b.ics"
    assert http.calls[0][2]["headers"]["Depth"] == "1"
    assert b'start="20261222T000000Z"' in http.calls[0][2]["data"]


async def test_discover_refuses_cross_origin_href():
    principal = "https://dav.example.com/dav/principals/jo/"
    http = FakeHTTP({
        ("PROPFIND", principal): (207, ms(resp(
            "/dav/principals/jo/", "<resourcetype><collection/><principal/></resourcetype>"
            "<C:calendar-home-set><href>https://evil.example.net/cal/</href>"
            "</C:calendar-home-set>"))),
    })
    with pytest.raises(CalDAVError):
        await CalDAVClient(http, principal, "u", "p").discover()
    assert [m for m, _, _ in http.calls] == ["PROPFIND"]  # never contacted evil host


# ---- v0.2: get / put_existing / delete ----

H = "http://h/c/e.ics"


def _c(routes):
    http = FakeHTTP(routes)
    return http, CalDAVClient(http, "http://h/", "u", "p")


async def test_get_returns_text_and_etag_verbatim():
    http, c = _c({("GET", H): (200, "ICS", {"ETag": '"abc"'})})
    assert await c.get(H) == ("ICS", '"abc"')
    http, c = _c({("GET", H): (200, "ICS", {"ETag": 'W/"w1"'})})
    assert await c.get(H) == ("ICS", 'W/"w1"')
    http, c = _c({("GET", H): (200, "ICS")})
    assert await c.get(H) == ("ICS", None)


async def test_get_relative_href_and_404():
    http, c = _c({("GET", H): (404, "")})
    with pytest.raises(CalDAVError) as ei:
        await c.get("/c/e.ics")
    assert ei.value.status == 404


async def test_put_existing_if_match_and_new_etag():
    http, c = _c({("PUT", H): (204, "", {"ETag": '"new"'})})
    assert await c.put_existing(H, "ICS", '"old"') == '"new"'
    h = http.calls[0][2]["headers"]
    assert h["If-Match"] == '"old"'
    assert h["Content-Type"] == "text/calendar; charset=utf-8"
    assert "If-None-Match" not in h
    assert http.calls[0][2]["data"] == b"ICS"


async def test_put_existing_no_etag_omits_if_match_and_no_new_etag():
    http, c = _c({("PUT", H): (204, "")})
    assert await c.put_existing(H, "ICS", None) is None
    assert "If-Match" not in http.calls[0][2]["headers"]


async def test_put_existing_weak_etag_omits_if_match():
    http, c = _c({("PUT", H): (204, "")})
    await c.put_existing(H, "ICS", 'W/"w1"')
    assert "If-Match" not in http.calls[0][2]["headers"]


async def test_put_existing_412():
    http, c = _c({("PUT", H): (412, "")})
    with pytest.raises(CalDAVError) as ei:
        await c.put_existing(H, "ICS", '"old"')
    assert ei.value.status == 412
    assert "changed" in str(ei.value)


async def test_delete_if_match_and_absent():
    http, c = _c({("DELETE", H): (204, "")})
    await c.delete(H, '"e1"')
    assert http.calls[0][2]["headers"]["If-Match"] == '"e1"'
    await c.delete(H, None)
    assert "If-Match" not in http.calls[1][2]["headers"]


async def test_delete_404_ok_and_412_raises():
    http, c = _c({("DELETE", H): (404, "")})
    assert await c.delete(H, '"e1"') is None
    http, c = _c({("DELETE", H): (412, "")})
    with pytest.raises(CalDAVError) as ei:
        await c.delete(H, '"e1"')
    assert ei.value.status == 412


async def test_other_status_still_errors():
    http, c = _c({("DELETE", H): (403, "")})
    with pytest.raises(CalDAVError) as ei:
        await c.delete(H, None)
    assert ei.value.status == 403


async def test_v02_methods_refuse_other_origin():
    evil = "http://evil.example/c/e.ics"
    http, c = _c({})
    for call in (c.get(evil), c.put_existing(evil, "x", None), c.delete(evil, None)):
        with pytest.raises(CalDAVError) as ei:
            await call
        assert ei.value.status is None
    assert http.calls == []


# ---- v0.3: organizer_address ----

def _addr_props(*hrefs):
    return ("<C:calendar-user-address-set>" + "".join(f"<href>{h}</href>" for h in hrefs)
            + "</C:calendar-user-address-set>")


def test_parse_user_address_picks_first_mailto_lowercased():
    r = parse_multistatus(ms(resp("/p/", _addr_props(
        "/principals/jo/", "MAILTO:Jo@Example.com", "mailto:other@example.com"))))[0]
    assert caldav.parse_user_address(r) == "jo@example.com"
    assert caldav.parse_user_address(parse_multistatus(ms(resp("/p/", _addr_props("/x/"))))[0]) is None
    assert caldav.parse_user_address(None) is None


async def test_organizer_address_via_principal():
    http = FakeHTTP({
        ("PROPFIND", ROOT): (207, ms(resp("/", "<current-user-principal><href>/p/</href>"
                                               "</current-user-principal>"))),
        ("PROPFIND", "http://srv:5232/p/"): (207, ms(resp("/p/", _addr_props(
            "/p/", "mailto:Jo@Example.com")))),
    })
    assert await CalDAVClient(http, ROOT, "u", "p").organizer_address() == "jo@example.com"


async def test_organizer_address_directly_on_configured_url():
    http = FakeHTTP({("PROPFIND", ROOT): (207, ms(resp("/", _addr_props("mailto:a@b.co"))))})
    assert await CalDAVClient(http, ROOT, "u", "p").organizer_address() == "a@b.co"
    assert len(http.calls) == 1


async def test_organizer_address_none_on_missing_property_or_failure():
    http = FakeHTTP({
        ("PROPFIND", ROOT): (207, ms(resp("/", "<current-user-principal><href>/p/</href>"
                                               "</current-user-principal>"))),
        ("PROPFIND", "http://srv:5232/p/"): (207, ms(resp("/p/", "<displayname>x</displayname>"))),
    })
    assert await CalDAVClient(http, ROOT, "u", "p").organizer_address() is None
    for route in ((500, "boom"), (207, "<not xml"), aiohttp.ClientError("down"),
                  asyncio.TimeoutError()):
        assert await CalDAVClient(FakeHTTP({("PROPFIND", ROOT): route}), ROOT, "u", "p"
                                  ).organizer_address() is None
    # a cross-origin principal is refused, not followed
    http = FakeHTTP({("PROPFIND", ROOT): (207, ms(resp("/", "<current-user-principal>"
                                                            "<href>http://evil.example/p/</href>"
                                                            "</current-user-principal>")))})
    assert await CalDAVClient(http, ROOT, "u", "p").organizer_address() is None


def test_parse_user_addresses_preferred_percent_decoded_validated():
    import logging
    r = parse_multistatus(ms(resp("/p/", _addr_props(
        "mailto:first@example.com", "mailto:not%20valid", "/principals/x/",
        "mailto:Pref%2Btag@Example.com"
    ).replace('<href>mailto:Pref', '<href preferred="1">mailto:Pref'))))[0]
    warnings = []

    class L:
        def warning(self, msg, *a):
            warnings.append(msg % a)
    assert caldav.parse_user_addresses(r, L()) == ["pref+tag@example.com", "first@example.com"]
    assert caldav.parse_user_address(r) == "pref+tag@example.com"
    assert len(warnings) == 1 and "not%20valid" in warnings[0]
