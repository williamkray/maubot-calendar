"""Thin async CalDAV client on aiohttp + xml.etree. See SPEC.md §3.4."""
from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import quote, unquote, urljoin, urlsplit
import xml.etree.ElementTree as ET

import aiohttp

from .models import Calendar

NS_D = "DAV:"
NS_C = "urn:ietf:params:xml:ns:caldav"
NS_A = "http://apple.com/ns/ical/"

ET.register_namespace("D", NS_D)
ET.register_namespace("C", NS_C)
ET.register_namespace("A", NS_A)

XML_CT = "application/xml; charset=utf-8"
REQUEST_TIMEOUT = 30


class CalDAVError(Exception):
    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


class StaleEventError(CalDAVError):
    """The event on the server no longer matches what the user was shown."""


def _q(ns: str, name: str) -> str:
    return f"{{{ns}}}{name}"


# ---------------------------------------------------------------------------
# Pure helpers (request building / response parsing)
# ---------------------------------------------------------------------------

def _xml_bytes(root: ET.Element) -> bytes:
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def build_propfind_body(props: list[tuple[str, str]]) -> bytes:
    """PROPFIND body requesting the given (namespace, localname) properties."""
    root = ET.Element(_q(NS_D, "propfind"))
    prop = ET.SubElement(root, _q(NS_D, "prop"))
    for ns, name in props:
        ET.SubElement(prop, _q(ns, name))
    return _xml_bytes(root)


def format_utc(dt: datetime) -> str:
    """CalDAV UTC date-time (YYYYMMDDTHHMMSSZ). Naive datetimes are taken as UTC."""
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y%m%dT%H%M%SZ")


def build_query_body(start: datetime, end: datetime) -> bytes:
    """calendar-query REPORT body: VCALENDAR/VEVENT with a time-range, asking for etag + data."""
    root = ET.Element(_q(NS_C, "calendar-query"))
    prop = ET.SubElement(root, _q(NS_D, "prop"))
    ET.SubElement(prop, _q(NS_D, "getetag"))
    ET.SubElement(prop, _q(NS_C, "calendar-data"))
    flt = ET.SubElement(root, _q(NS_C, "filter"))
    vcal = ET.SubElement(flt, _q(NS_C, "comp-filter"), {"name": "VCALENDAR"})
    vevent = ET.SubElement(vcal, _q(NS_C, "comp-filter"), {"name": "VEVENT"})
    ET.SubElement(vevent, _q(NS_C, "time-range"),
                  {"start": format_utc(start), "end": format_utc(end)})
    return _xml_bytes(root)


@dataclass
class DavResponse:
    href: str                                   # as sent by the server (unresolved)
    props: dict[str, ET.Element] = field(default_factory=dict)  # only from 200 propstats
    status: Optional[int] = None                # response-level status, if any


def _parse_status(text: Optional[str]) -> Optional[int]:
    # "HTTP/1.1 200 OK"
    parts = (text or "").split()
    if len(parts) >= 2 and parts[1].isdigit():
        return int(parts[1])
    return None


def parse_multistatus(text: str | bytes) -> list[DavResponse]:
    """Parse a 207 multistatus. Only properties from propstat blocks with a 200 status are kept
    (404/403 propstats are dropped), keyed by '{ns}local'."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as e:
        raise CalDAVError(f"Server returned malformed XML: {e}") from e
    out: list[DavResponse] = []
    for resp in root.iter(_q(NS_D, "response")):
        href_el = resp.find(_q(NS_D, "href"))
        if href_el is None or not (href_el.text or "").strip():
            continue
        r = DavResponse(href=href_el.text.strip(),
                        status=_parse_status(resp.findtext(_q(NS_D, "status"))))
        for ps in resp.findall(_q(NS_D, "propstat")):
            status = _parse_status(ps.findtext(_q(NS_D, "status")))
            if status is not None and status != 200:
                continue
            prop = ps.find(_q(NS_D, "prop"))
            if prop is None:
                continue
            for child in prop:
                r.props.setdefault(child.tag, child)
        out.append(r)
    return out


def resolve_href(base_url: str, href: str) -> str:
    """Absolute URL for an href (full URL, absolute path or relative path) against base_url.
    Percent-encoding is preserved as sent by the server."""
    return urljoin(base_url, href.strip())


def _norm_path(url: str) -> str:
    return unquote(urlsplit(url).path).rstrip("/")


def same_resource(a: str, b: str) -> bool:
    """True if two URLs point at the same path (ignores trailing slash and %-encoding)."""
    return _norm_path(a) == _norm_path(b)


def _href_prop(r: DavResponse, ns: str, name: str) -> Optional[str]:
    """First <D:href> inside a property such as current-user-principal / calendar-home-set."""
    el = r.props.get(_q(ns, name))
    if el is None:
        return None
    h = el.find(_q(NS_D, "href"))
    if h is not None and (h.text or "").strip():
        return h.text.strip()
    return None


_ADDR_RE = re.compile(r"[A-Za-z0-9._%+'\-]+@[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?"
                      r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]*[A-Za-z0-9])?)+")


def parse_user_addresses(r: Optional[DavResponse], log=None) -> list[str]:
    """All valid mailto: addresses of C:calendar-user-address-set (RFC 6638), lowercase, without
    the "mailto:" prefix, percent-decoded, deduplicated. Hrefs marked preferred="1" (CalendarServer
    attribute) come first. Invalid mailto values are logged at WARNING and skipped."""
    if r is None:
        return []
    el = r.props.get(_q(NS_C, "calendar-user-address-set"))
    if el is None:
        return []
    pref: list[str] = []
    rest: list[str] = []
    for h in el.findall(_q(NS_D, "href")):
        text = (h.text or "").strip()
        if not text.lower().startswith("mailto:"):
            continue
        addr = unquote(text[7:].split("?", 1)[0]).strip().lower()
        if not (len(addr) <= 254 and _ADDR_RE.fullmatch(addr)):
            if log:
                log.warning("ignoring invalid calendar-user-address %r", text[:100])
            continue
        bucket = pref if (h.get("preferred") or "").strip() == "1" else rest
        if addr not in pref and addr not in rest:
            bucket.append(addr)
    return pref + [a for a in rest if a not in pref]


def parse_user_address(r: Optional[DavResponse], log=None) -> Optional[str]:
    """Preferred (else first) valid mailto: address of C:calendar-user-address-set; None if absent."""
    addrs = parse_user_addresses(r, log)
    return addrs[0] if addrs else None


def _is_calendar(r: DavResponse) -> bool:
    rt = r.props.get(_q(NS_D, "resourcetype"))
    return rt is not None and rt.find(_q(NS_C, "calendar")) is not None


def _supports_vevent(r: DavResponse) -> bool:
    comps = r.props.get(_q(NS_C, "supported-calendar-component-set"))
    if comps is None:
        return True  # absent: assume yes
    names = [c.get("name", "").upper() for c in comps.findall(_q(NS_C, "comp"))]
    return not names or "VEVENT" in names


def _calendar_tz(r: DavResponse) -> Optional[str]:
    el = r.props.get(_q(NS_C, "calendar-timezone"))
    if el is None or not (el.text or "").strip():
        return None
    try:
        from .ical import parse_vtimezone_tzid
        return parse_vtimezone_tzid(el.text)
    except Exception:
        return None


def _calendar_from_response(base_url: str, r: DavResponse) -> Calendar:
    url = resolve_href(base_url, r.href)
    if not url.endswith("/"):
        url += "/"
    name = ""
    dn = r.props.get(_q(NS_D, "displayname"))
    if dn is not None:
        name = (dn.text or "").strip()
    if not name:
        segs = [s for s in urlsplit(url).path.split("/") if s]
        name = unquote(segs[-1]) if segs else url
    return Calendar(url=url, name=name, tz=_calendar_tz(r))


def parse_calendars(base_url: str, responses: list[DavResponse]) -> list[Calendar]:
    """Calendar collections (C:calendar resourcetype, VEVENT-capable) from a Depth:1 listing."""
    return [_calendar_from_response(base_url, r) for r in responses
            if _is_calendar(r) and _supports_vevent(r)]


def parse_query_results(base_url: str, responses: list[DavResponse]) -> list[tuple[str, str]]:
    out = []
    for r in responses:
        el = r.props.get(_q(NS_C, "calendar-data"))
        if el is None or not (el.text or "").strip():
            continue
        out.append((resolve_href(base_url, r.href), el.text))
    return out


def _status_message(status: int, what: str, url: str) -> str:
    if status == 401:
        return f"CalDAV authentication failed (401) for {url}: check username and app password"
    if status == 403:
        return f"CalDAV access forbidden (403) for {url}: wrong URL or insufficient permissions"
    if status == 404:
        return f"CalDAV URL not found (404): {url}: check the configured URL"
    if status == 412:
        return f"CalDAV precondition failed (412) for {what}: resource already exists"
    return f"CalDAV {what} failed with HTTP {status} for {url}"


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

_DISCOVERY_PROPS = [
    (NS_D, "resourcetype"), (NS_D, "displayname"), (NS_D, "current-user-principal"),
    (NS_C, "calendar-home-set"), (NS_C, "supported-calendar-component-set"),
    (NS_C, "calendar-timezone"),
]
_LISTING_PROPS = [
    (NS_D, "resourcetype"), (NS_D, "displayname"),
    (NS_C, "supported-calendar-component-set"), (NS_C, "calendar-timezone"),
    (NS_A, "calendar-color"),
]


class CalDAVClient:
    def __init__(self, http: aiohttp.ClientSession, url: str, username: str, password: str,
                 log=None) -> None:
        self.http = http
        self.url = url
        self.auth = aiohttp.BasicAuth(username, password, encoding="utf-8")
        self.log = log

    async def _request(self, method: str, url: str, *, body: bytes | str | None = None,
                       headers: Optional[dict] = None, ok: tuple[int, ...] = (200, 207),
                       what: str = "", out_headers: Optional[dict] = None) -> tuple[int, str]:
        what = what or method
        try:
            async with self.http.request(
                    method, url, data=body, headers=headers or {}, auth=self.auth,
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT)) as resp:
                status = resp.status
                text = await resp.text()
                if out_headers is not None:
                    out_headers.update(
                        (k.lower(), v) for k, v in (getattr(resp, "headers", None) or {}).items())
        except asyncio.TimeoutError as e:
            raise CalDAVError(f"CalDAV {what} timed out after {REQUEST_TIMEOUT}s: {url}") from e
        except aiohttp.ClientError as e:
            raise CalDAVError(f"Could not connect to CalDAV server at {url}: {e}") from e
        if status not in ok:
            raise CalDAVError(_status_message(status, what, url), status)
        return status, text

    async def _propfind(self, url: str, depth: int,
                        props: list[tuple[str, str]]) -> list[DavResponse]:
        _, text = await self._request(
            "PROPFIND", url, body=build_propfind_body(props),
            headers={"Depth": str(depth), "Content-Type": XML_CT}, ok=(207,),
            what="PROPFIND")
        return parse_multistatus(text)

    @staticmethod
    def _self_response(url: str, responses: list[DavResponse]) -> Optional[DavResponse]:
        for r in responses:
            if same_resource(resolve_href(url, r.href), url):
                return r
        return responses[0] if len(responses) == 1 else None

    def _same_origin(self, url: str) -> bool:
        a, b = urlsplit(url), urlsplit(self.url)

        def port(u):
            return u.port or {"http": 80, "https": 443}.get(u.scheme)
        return (a.scheme, (a.hostname or "").lower(), port(a)) == \
            (b.scheme, (b.hostname or "").lower(), port(b))

    def _check_origin(self, url: str) -> str:
        if not self._same_origin(url):
            raise CalDAVError(f"Refusing to follow discovery href to a different origin: {url}")
        return url

    async def discover(self) -> list[Calendar]:
        """See module stub docstring: calendar URL, server root, or principal URL."""
        responses = await self._propfind(self.url, 0, _DISCOVERY_PROPS)
        me = self._self_response(self.url, responses)
        if me is None:
            raise CalDAVError(f"CalDAV server returned no data for {self.url}")
        if _is_calendar(me):
            if not _supports_vevent(me):
                raise CalDAVError(f"Calendar at {self.url} does not support events (VEVENT)")
            return [_calendar_from_response(self.url, me)]

        home = _href_prop(me, NS_C, "calendar-home-set")
        base = self.url
        if home is None:
            principal = _href_prop(me, NS_D, "current-user-principal")
            if principal is not None:
                principal_url = self._check_origin(resolve_href(self.url, principal))
                if same_resource(principal_url, self.url):
                    raise CalDAVError(f"No calendar-home-set found at {self.url}")
                presp = await self._propfind(principal_url, 0, [(NS_C, "calendar-home-set")])
                pme = self._self_response(principal_url, presp)
                home = _href_prop(pme, NS_C, "calendar-home-set") if pme else None
                base = principal_url
        if home is None:
            # No calendar-home-set advertised: the principal (or the URL itself) is the home.
            home_url = base
        else:
            home_url = self._check_origin(resolve_href(base, home))

        listing = await self._propfind(home_url, 1, _LISTING_PROPS)
        cals = [x for x in parse_calendars(home_url, listing) if self._same_origin(x.url)]
        if not cals:
            raise CalDAVError(f"No event calendars found at {home_url}")
        return cals

    async def organizer_addresses(self) -> list[str]:
        """The user's own email addresses from the principal's C:calendar-user-address-set
        (RFC 6638), preferred first; [] if unavailable. Never raises."""
        try:
            props = [(NS_D, "current-user-principal"), (NS_C, "calendar-user-address-set")]
            me = self._self_response(self.url, await self._propfind(self.url, 0, props))
            if me is None:
                return []
            addrs = parse_user_addresses(me, self.log)
            if addrs:
                return addrs
            principal = _href_prop(me, NS_D, "current-user-principal")
            if principal is None:
                return []
            principal_url = self._check_origin(resolve_href(self.url, principal))
            presp = await self._propfind(principal_url, 0, [(NS_C, "calendar-user-address-set")])
            return parse_user_addresses(self._self_response(principal_url, presp), self.log)
        except Exception as e:
            if self.log:
                self.log.warning("could not discover organizer address: %s", e)
            return []

    async def organizer_address(self) -> Optional[str]:
        """Preferred organizer address, or None. Never raises."""
        addrs = await self.organizer_addresses()
        return addrs[0] if addrs else None

    async def query(self, cal: Calendar, start: datetime, end: datetime) -> list[tuple[str, str]]:
        _, text = await self._request(
            "REPORT", cal.url, body=build_query_body(start, end),
            headers={"Depth": "1", "Content-Type": XML_CT}, ok=(207,), what="REPORT")
        return parse_query_results(cal.url, parse_multistatus(text))

    async def put(self, cal: Calendar, uid: str, ics: str) -> str:
        url = resolve_href(cal.url if cal.url.endswith("/") else cal.url + "/",
                           quote(uid, safe="") + ".ics")
        await self._request(
            "PUT", url, body=ics.encode("utf-8"),
            headers={"Content-Type": "text/calendar; charset=utf-8", "If-None-Match": "*"},
            ok=(201, 204), what="PUT")
        return url


    # ---- v0.2: read / update / delete a single resource ----

    def _resource_url(self, href: str) -> str:
        return self._check_origin(resolve_href(self.url, href))

    @staticmethod
    def _if_match(etag: Optional[str]) -> dict:
        """If-Match header for an ETag exactly as the server sent it (quotes included).

        No ETag (server did not send one) -> header omitted: the write is unconditional.
        Weak ETags (W/"...") are also omitted: If-Match uses strong comparison (RFC 7232 3.1),
        so a compliant server would answer 412 for a weak validator every time. Both cases lose
        lost-update protection, but keep editing working on such servers."""
        if not etag or etag.startswith(("W/", "w/")):
            return {}
        return {"If-Match": etag}

    async def get(self, href: str) -> tuple[str, Optional[str]]:
        """GET the .ics resource; returns (ics text, ETag or None). 404 -> CalDAVError(404)."""
        url = self._resource_url(href)
        hdrs: dict = {}
        _, text = await self._request("GET", url, ok=(200,), what="GET", out_headers=hdrs)
        return text, hdrs.get("etag") or None

    async def put_existing(self, href: str, ics: str, etag: Optional[str]) -> Optional[str]:
        """Overwrite an existing resource, conditional on `etag` (see _if_match). Returns the
        new ETag if the server sends one. 412 -> CalDAVError(412, event changed on the server)."""
        url = self._resource_url(href)
        hdrs: dict = {}
        try:
            await self._request(
                "PUT", url, body=ics.encode("utf-8"),
                headers={"Content-Type": "text/calendar; charset=utf-8", **self._if_match(etag)},
                ok=(200, 201, 204), what="PUT", out_headers=hdrs)
        except CalDAVError as e:
            if e.status == 412:
                raise CalDAVError("CalDAV precondition failed (412): the event changed on "
                                  "the server since it was read", 412) from e
            raise
        return hdrs.get("etag") or None

    async def delete(self, href: str, etag: Optional[str]) -> None:
        """DELETE conditional on `etag`. 404 counts as success (already gone); 412 raises."""
        url = self._resource_url(href)
        try:
            await self._request("DELETE", url, headers=self._if_match(etag),
                                ok=(200, 202, 204, 404), what="DELETE")
        except CalDAVError as e:
            if e.status == 412:
                raise CalDAVError("CalDAV precondition failed (412): the event changed on "
                                  "the server since it was read", 412) from e
            raise
