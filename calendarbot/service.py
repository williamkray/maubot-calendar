"""CalDAVCalendarService: glue over caldav.CalDAVClient + ical, implements agent.CalendarService."""
from __future__ import annotations

import asyncio
import functools
import hashlib
import logging
import uuid
from collections import OrderedDict
from datetime import datetime, time, timedelta, timezone
from typing import Optional
from urllib.parse import quote, unquote, urljoin, urlsplit

from . import ical
from .caldav import CalDAVClient, CalDAVError, StaleEventError, resolve_href
from .models import Attendee, Calendar, EventInstance, EventRef, NewEvent, Proposal
from .tz import UTC, get_tz, resolve_default_tz


def _origin(u) -> tuple:
    return (u.scheme, (u.hostname or "").lower(),
            u.port or {"http": 80, "https": 443}.get(u.scheme))


def new_uid() -> str:
    return uuid.uuid4().hex + "@calendaragent"


REGISTRY_SIZE = 2000


def event_id(inst: EventInstance) -> str:
    """Deterministic short handle for an event instance (SPEC 10.1)."""
    slot = inst.recurrence_id if inst.recurrence_id is not None else inst.start
    raw = f"{inst.href or ''}|{slot.isoformat()}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def calendar_slug(cal: Calendar) -> str:
    """Last non-empty path segment of the calendar URL."""
    path = cal.url.split("?", 1)[0].rstrip("/")
    return unquote(path.rsplit("/", 1)[-1])


class CalDAVCalendarService:
    def __init__(self, client: CalDAVClient, default_calendar: str, config_tz: str, log=None,
                 organizer_email: str = "", organizer_name: str = "",
                 read_only_calendars: Optional[list[str]] = None) -> None:
        self.client = client
        self.default_name = (default_calendar or "").strip()
        self.read_only_names: list[str] = [
            str(n).strip() for n in (read_only_calendars or []) if n and str(n).strip()]
        self.config_tz = (config_tz or "").strip()
        self.log = log or logging.getLogger(__name__)
        self._calendars: list[Calendar] = []
        self._default: Optional[Calendar] = None
        self.tz_name: str = "UTC"
        self.tz = UTC
        self.tz_source: str = "fallback"
        self.config_organizer_email = (organizer_email or "").strip().lower()
        self.config_organizer_name = (organizer_name or "").strip()
        self.organizer: Optional[Attendee] = None
        self.organizer_verified: bool = False
        self.organizer_addresses: set[str] = set()  # all known own addresses, lowercase
        self.ready = False
        self._registry: "OrderedDict[str, tuple[EventRef, EventInstance]]" = OrderedDict()

    # ------------------------------------------------------------------ discovery

    def _match(self, cals: list[Calendar], name: str) -> Optional[Calendar]:
        key = name.strip().lower()
        if not key:
            return None
        for c in cals:
            if c.name.lower() == key or calendar_slug(c).lower() == key:
                return c
        return None

    def _read_only(self, cal: Calendar) -> bool:
        keys = {cal.name.strip().lower(), calendar_slug(cal).lower()}
        return any(n.strip().lower() in keys for n in self.read_only_names)

    def is_read_only(self, cal: Calendar) -> bool:
        """True if `cal` matches a read_only_calendars entry (displayname or URL slug)."""
        return self._read_only(cal)

    def _check_writable(self, cal: Calendar) -> None:
        if self.is_read_only(cal):
            raise CalDAVError(f"calendar {cal.name!r} is read-only for this bot")

    async def refresh(self) -> None:
        cals = await self.client.discover()
        if not cals:
            raise CalDAVError("No calendars found")
        for n in self.read_only_names:
            if self._match(cals, n) is None:
                self.log.warning("read_only_calendars entry %r matches no calendar", n)
        default = self._match(cals, self.default_name) if self.default_name else None
        if self.default_name and default is None:
            self.log.warning("default_calendar %r not found; using %r", self.default_name, cals[0].name)
        default = default or cals[0]
        if self._read_only(default):
            writable = next((c for c in cals if not self._read_only(c)), None)
            if writable is not None:
                self.log.warning("default calendar %r is read-only; using %r instead",
                                 default.name, writable.name)
                default = writable
            else:
                self.log.warning("every calendar is read-only; the bot cannot write events")
        self.tz_name, self.tz = resolve_default_tz(self.config_tz, default.tz)
        if get_tz(self.config_tz) is not None:
            self.tz_source = "config"
        elif get_tz(default.tz) is not None:
            self.tz_source = "calendar"
        else:
            self.tz_source = "fallback"
            self.log.warning("No usable timezone in config or calendar; using UTC")
        self.organizer = await self._resolve_organizer()
        self._calendars = cals
        self._default = default
        self.ready = True
        self.log.info("CalDAV: %d calendar(s), default %r, timezone %s (from %s)",
                      len(cals), default.name, self.tz_name, self.tz_source)

    async def _resolve_organizer(self) -> Optional[Attendee]:
        """Always try server discovery. Config overrides it; a configured address the server
        does not list is flagged (invitations may not be sent). Sets `organizer_verified`."""
        found: list[str] = []
        try:
            fn = getattr(self.client, "organizer_addresses", None)
            if fn is not None:
                found = [a.strip().lower() for a in await fn() or []]
            else:
                addr = await self.client.organizer_address()
                found = [addr.strip().lower()] if addr else []
        except Exception as e:  # discovery should not raise; be safe
            self.log.warning("organizer discovery failed: %s", e)
        self.organizer_addresses = set(found)
        if self.config_organizer_email:
            self.organizer_addresses.add(self.config_organizer_email)
            self.organizer_verified = bool(found) and self.config_organizer_email in found
            if found and not self.organizer_verified:
                self.log.warning(
                    "organizer_email %s is not among the addresses the server reports for this "
                    "account (%s); invitations may not be sent", self.config_organizer_email,
                    ", ".join(found))
            return Attendee(self.config_organizer_email, self.config_organizer_name)
        if found:
            self.organizer_verified = True
            return Attendee(found[0], self.config_organizer_name)
        self.organizer_verified = False
        return None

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

    def calendar_for_href(self, href: str) -> Optional[Calendar]:
        """The discovered calendar whose collection URL is the longest path-prefix of `href`
        (same origin; percent-encoding and trailing slashes ignored). None if no calendar
        contains it: callers must fail closed."""
        if not href or not href.strip():
            return None
        cals = self._calendars
        if not cals:
            return None
        base = getattr(self.client, "url", None) or cals[0].url
        try:
            h = urlsplit(urljoin(base, href.strip()))
        except ValueError:
            return None
        hpath = unquote(h.path)
        best: Optional[Calendar] = None
        best_len = -1
        for c in cals:
            u = urlsplit(c.url)
            if _origin(u) != _origin(h):
                continue
            p = unquote(u.path).rstrip("/")
            if (hpath == p or hpath.startswith(p + "/")) and len(p) > best_len:
                best, best_len = c, len(p)
        return best

    def _calendar_for_target(self, target: EventRef) -> Calendar:
        cal = self.calendar_for_href(target.href)
        if cal is None:
            raise CalDAVError("can't tell which calendar this event is on; refusing to write "
                              f"({target.href})")
        return cal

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
        loop = asyncio.get_running_loop()

        async def one(cal: Calendar) -> list[EventInstance]:
            res: list[EventInstance] = []
            for href, ics in await self.client.query(cal, start, end):
                parsed = await loop.run_in_executor(None, functools.partial(
                    ical.parse_events, ics, self.tz, start, end, href, cal.name))
                for e in parsed:
                    e.calendar_url = cal.url
                res.extend(parsed)
            return res

        results = await asyncio.gather(*(one(c) for c in targets), return_exceptions=True)
        out: list[EventInstance] = []
        failures = []
        for cal, r in zip(targets, results):
            if isinstance(r, BaseException):
                if not isinstance(r, Exception):
                    raise r
                self.log.warning("event lookup failed for calendar %r: %s", cal.name, r)
                failures.append(r)
            else:
                out.extend(r)
        if failures and (calendar or len(failures) == len(targets)):
            raise failures[0]
        if query and query.strip():
            q = query.strip().lower()
            out = [e for e in out
                   if q in f"{e.summary}\n{e.location}\n{e.description}".lower()]
        out.sort(key=self._sort_key)
        for e in out:
            self._register(e)
        return out

    # ------------------------------------------------------------------ event handles

    def _register(self, inst: EventInstance) -> Optional[str]:
        if not inst.href:
            return None
        eid = event_id(inst)
        ref = EventRef(calendar=inst.calendar, href=inst.href, uid=inst.uid,
                       occurrence=inst.recurrence_id if inst.recurrence_id is not None else inst.start,
                       recurring=inst.recurring)
        self._registry[eid] = (ref, inst)
        self._registry.move_to_end(eid)
        while len(self._registry) > REGISTRY_SIZE:
            self._registry.popitem(last=False)
        return eid

    def event_id(self, inst: EventInstance) -> str:
        return event_id(inst)

    def resolve(self, eid: str) -> Optional[tuple[EventRef, EventInstance]]:
        found = self._registry.get(eid)
        if found is not None:
            self._registry.move_to_end(eid)
        return found

    @staticmethod
    def _same_slot(a, b) -> bool:
        if isinstance(a, datetime) and isinstance(b, datetime):
            return a == b
        if isinstance(a, datetime) or isinstance(b, datetime):
            return False
        return a == b

    def _as_aware(self, v) -> datetime:
        if isinstance(v, datetime):
            return v if v.tzinfo else v.replace(tzinfo=self.tz)
        return datetime.combine(v, time(0), tzinfo=self.tz)

    async def load_target(self, ref: EventRef, instance: Optional[EventInstance] = None
                          ) -> tuple[EventInstance, str, Optional[str]]:
        """GET the resource; returns (snapshot, ics, etag). The snapshot is ALWAYS parsed from
        the freshly fetched resource (the instance filling ref.occurrence). If `instance` (what
        the user saw) differs from it in summary/start/end, raise StaleEventError."""
        ics, etag = await self.client.get(ref.href)
        occ = ref.occurrence
        points = [self._as_aware(v) for v in (occ, instance.start if instance else None)
                  if v is not None]
        if points:
            ws, we = min(points) - timedelta(days=1), max(points) + timedelta(days=2)
        else:
            ws = datetime(1970, 1, 1, tzinfo=self.tz)
            we = datetime(2100, 1, 1, tzinfo=self.tz)
        loop = asyncio.get_running_loop()
        found = await loop.run_in_executor(None, functools.partial(
            ical.parse_events, ics, self.tz, ws, we, ref.href, ref.calendar))
        found = [e for e in found if e.uid == ref.uid]
        if not found:
            raise CalDAVError("event no longer found on the server", 404)
        if occ is not None:
            found = [e for e in found
                     if self._same_slot(e.recurrence_id if e.recurrence_id is not None
                                        else e.start, occ)]
            if not found:
                raise StaleEventError("that occurrence no longer exists as it was shown", 409)
        fresh = found[0]
        fresh.calendar_url = instance.calendar_url if instance is not None else (
            (self.calendar_for_href(ref.href) or Calendar("", "")).url)
        if instance is not None and (
                fresh.summary != instance.summary
                or not self._same_slot(fresh.start, instance.start)
                or not self._same_slot(fresh.end, instance.end)):
            raise StaleEventError("the event changed since it was listed", 409)
        return fresh, ics, etag

    # ------------------------------------------------------------------ writing

    async def create(self, event: NewEvent, calendar: Calendar, uid: Optional[str] = None) -> str:
        """PUT the event and return its href. With a caller-supplied `uid` (stable per
        proposal), a 412 means an earlier attempt already created it: return the href as
        success. Without one, generate a UID and retry once with a fresh one on a 412."""
        self._check_writable(calendar)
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

    async def apply(self, proposal: Proposal, confirmed_by: str) -> str:
        """Write a confirmed proposal (SPEC 10.3). Returns the href (create/update) or "".
        An ETag mismatch, or a 412 from the server, raises CalDAVError(status=412)."""
        now = datetime.now(timezone.utc)
        # Re-checked here: the config may have changed since the proposal was made.
        if proposal.action == "create" or proposal.target is None:
            self._check_writable(proposal.calendar)
        else:
            self._check_writable(self._calendar_for_target(proposal.target))
        if proposal.action == "create":
            proposal.event.created_by = str(confirmed_by)
            if proposal.event.attendees and proposal.event.organizer is None:
                proposal.event.organizer = self.organizer
            return await self.create(proposal.event, proposal.calendar, uid=proposal.uid or None)
        target = proposal.target
        if target is None:
            raise CalDAVError("proposal has no target")
        if proposal.action == "delete" and not (target.recurring and proposal.scope == "occurrence"):
            if self._weak(proposal.etag):
                ics, etag = await self.client.get(target.href)
                self._check_unchanged(proposal, ics, etag)
            await self.client.delete(target.href, proposal.etag)
            return ""
        ics, etag = await self.client.get(target.href)
        self._check_unchanged(proposal, ics, etag)
        try:
            if proposal.action == "update":
                if proposal.changes is None:
                    raise CalDAVError("update proposal has no changes")
                new_ics = ical.update_event(ics, target.uid, proposal.changes, now,
                                            organizer=self.organizer)
            elif proposal.action == "delete":
                new_ics = ical.add_exdate(ics, target.uid, target.occurrence, now)
            else:
                raise CalDAVError(f"unknown proposal action {proposal.action!r}")
        except ValueError as e:
            raise CalDAVError(f"could not edit the event: {e}") from e
        await self.client.put_existing(target.href, new_ics, proposal.etag)
        return target.href

    @staticmethod
    def _weak(etag: Optional[str]) -> bool:
        return not etag or etag.strip().startswith(("W/", "w/"))

    def _check_unchanged(self, proposal: Proposal, ics: str, etag: Optional[str]) -> None:
        """The resource must still be what was proposed against (CalDAVError 412 otherwise).
        A strong proposal ETag is compared as-is; with a weak/missing one, compare the ETag
        strings if both exist, else the sha256 of the body captured at proposal time."""
        err = CalDAVError("CalDAV precondition failed (412): the event changed on the "
                          "server since it was proposed", 412)
        if not self._weak(proposal.etag):
            if etag != proposal.etag:
                raise err
            return
        if proposal.etag is not None and etag is not None:
            if etag != proposal.etag:
                raise err
            return
        if proposal.ics_hash is not None and ical.ics_digest(ics) != proposal.ics_hash:
            raise err
