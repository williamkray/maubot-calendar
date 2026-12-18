"""CalDAVCalendarService: glue over caldav.CalDAVClient + ical, implements agent.CalendarService."""
from __future__ import annotations

import asyncio
import functools
import logging
import uuid
from datetime import datetime, time, timezone
from typing import Optional
from urllib.parse import quote, unquote

from . import ical
from .caldav import CalDAVClient, CalDAVError, resolve_href
from .models import Calendar, EventInstance, NewEvent
from .tz import UTC, get_tz, resolve_default_tz


def new_uid() -> str:
    return uuid.uuid4().hex + "@calendaragent"


def calendar_slug(cal: Calendar) -> str:
    """Last non-empty path segment of the calendar URL."""
    path = cal.url.split("?", 1)[0].rstrip("/")
    return unquote(path.rsplit("/", 1)[-1])


class CalDAVCalendarService:
    def __init__(self, client: CalDAVClient, default_calendar: str, config_tz: str, log=None) -> None:
        self.client = client
        self.default_name = (default_calendar or "").strip()
        self.config_tz = (config_tz or "").strip()
        self.log = log or logging.getLogger(__name__)
        self._calendars: list[Calendar] = []
        self._default: Optional[Calendar] = None
        self.tz_name: str = "UTC"
        self.tz = UTC
        self.tz_source: str = "fallback"
        self.ready = False

    # ------------------------------------------------------------------ discovery

    def _match(self, cals: list[Calendar], name: str) -> Optional[Calendar]:
        key = name.strip().lower()
        if not key:
            return None
        for c in cals:
            if c.name.lower() == key or calendar_slug(c).lower() == key:
                return c
        return None

    async def refresh(self) -> None:
        cals = await self.client.discover()
        if not cals:
            raise CalDAVError("No calendars found")
        default = self._match(cals, self.default_name) if self.default_name else None
        if self.default_name and default is None:
            self.log.warning("default_calendar %r not found; using %r", self.default_name, cals[0].name)
        default = default or cals[0]
        self.tz_name, self.tz = resolve_default_tz(self.config_tz, default.tz)
        if get_tz(self.config_tz) is not None:
            self.tz_source = "config"
        elif get_tz(default.tz) is not None:
            self.tz_source = "calendar"
        else:
            self.tz_source = "fallback"
            self.log.warning("No usable timezone in config or calendar; using UTC")
        self._calendars = cals
        self._default = default
        self.ready = True
        self.log.info("CalDAV: %d calendar(s), default %r, timezone %s (from %s)",
                      len(cals), default.name, self.tz_name, self.tz_source)

    async def ensure_ready(self) -> None:
        if not self.ready:
            await self.refresh()

    def calendars(self) -> list[Calendar]:
        return list(self._calendars)

    def default_calendar(self) -> Calendar:
        if self._default is None:
            raise CalDAVError("Calendar discovery has not completed")
        return self._default

    def get_calendar(self, name_or_slug: Optional[str]) -> Optional[Calendar]:
        if not name_or_slug or not name_or_slug.strip():
            return self._default
        return self._match(self._calendars, name_or_slug)

    # ------------------------------------------------------------------ reading

    def _sort_key(self, e: EventInstance) -> datetime:
        s = e.start
        if isinstance(s, datetime):
            return s if s.tzinfo else s.replace(tzinfo=self.tz)
        return datetime.combine(s, time(0), tzinfo=self.tz)

    async def find_events(self, start: datetime, end: datetime, query: Optional[str] = None,
                          calendar: Optional[str] = None) -> list[EventInstance]:
        if calendar:
            cal = self.get_calendar(calendar)
            if cal is None:
                raise CalDAVError(f"Unknown calendar: {calendar!r}")
            targets = [cal]
        else:
            targets = self.calendars()
        out: list[EventInstance] = []
        for cal in targets:
            loop = asyncio.get_running_loop()
            for href, ics in await self.client.query(cal, start, end):
                out.extend(await loop.run_in_executor(None, functools.partial(
                    ical.parse_events, ics, self.tz, start, end, href, cal.name)))
        if query and query.strip():
            q = query.strip().lower()
            out = [e for e in out
                   if q in f"{e.summary}\n{e.location}\n{e.description}".lower()]
        out.sort(key=self._sort_key)
        return out

    # ------------------------------------------------------------------ writing

    async def create(self, event: NewEvent, calendar: Calendar, uid: Optional[str] = None) -> str:
        """PUT the event and return its href. With a caller-supplied `uid` (stable per
        proposal), a 412 means an earlier attempt already created it: return the href as
        success. Without one, generate a UID and retry once with a fresh one on a 412."""
        if uid:
            ics = ical.build_event(event, uid, datetime.now(timezone.utc))
            try:
                return await self.client.put(calendar, uid, ics)
            except CalDAVError as e:
                if e.status == 412:
                    self.log.info("event %s already exists (earlier attempt); treating as created", uid)
                    return resolve_href(calendar.url if calendar.url.endswith("/") else calendar.url + "/",
                                    quote(uid, safe="") + ".ics")
                raise
        for attempt in (0, 1):
            uid = new_uid()
            ics = ical.build_event(event, uid, datetime.now(timezone.utc))
            try:
                return await self.client.put(calendar, uid, ics)
            except CalDAVError as e:
                if e.status == 412 and attempt == 0:
                    self.log.warning("UID collision creating event; retrying")
                    continue
                raise
        raise CalDAVError("unreachable")  # pragma: no cover
