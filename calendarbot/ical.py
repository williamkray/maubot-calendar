"""Minimal hand-rolled iCalendar (RFC 5545) support. No `icalendar` package available.
See SPEC.md §3.6, §3.7."""
from __future__ import annotations

import calendar as _calendar
import hashlib
import re
from urllib.parse import unquote
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Optional

from dateutil.rrule import DAILY, HOURLY, MINUTELY, SECONDLY, WEEKLY, rrulestr, rruleset
from dateutil.tz import tzutc

from .models import Attendee, EventInstance, NewEvent
from .tz import UTC, get_tz

PRODID = "-//maubot-calendar//Calendar Agent//EN"

# Safety caps for RRULE expansion (hostile / degenerate rules such as FREQ=SECONDLY).
_MAX_ITERATIONS = 50000
_MAX_INSTANCES_PER_EVENT = 2000
_MAX_TOTAL_ITERATIONS = 100000   # per parse_events call

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


# --------------------------------------------------------------------------- text


def escape_text(s: str) -> str:
    """Escape TEXT values: backslash, ';', ',', newline -> \\n."""
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = _CONTROL_RE.sub("", s)
    s = s.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\n", "\\n")
    return s


def _unescape_text(s: str) -> str:
    def repl(m: re.Match) -> str:
        c = m.group(1)
        return "\n" if c in "nN" else c

    return re.sub(r"\\(.)", repl, s, flags=re.S)


def fold_line(line: str) -> str:
    """Fold to <=75 octets per physical line (UTF-8 safe, never split a codepoint),
    continuation lines prefixed with a single space, joined by CRLF."""
    if len(line.encode("utf-8", "replace")) <= 75:
        return line
    parts: list[str] = []
    cur: list[str] = []
    size = 0
    limit = 75
    for ch in line:
        n = len(ch.encode("utf-8", "replace"))
        if size + n > limit:
            parts.append("".join(cur))
            cur, size, limit = [], 0, 74  # continuation lines lose one octet to the space
        cur.append(ch)
        size += n
    if cur:
        parts.append("".join(cur))
    return "\r\n ".join(parts)


# --------------------------------------------------------------------------- VTIMEZONE

_DOW = ["MO", "TU", "WE", "TH", "FR", "SA", "SU"]


def _fmt_offset(td: timedelta) -> str:
    total = int(td.total_seconds())
    sign = "-" if total < 0 else "+"
    total = abs(total)
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{sign}{h:02d}{m:02d}" + (f"{s:02d}" if s else "")


def _utc_offset(zone: tzinfo, when_utc: datetime) -> timedelta:
    return when_utc.astimezone(zone).utcoffset() or timedelta(0)


def _transitions(zone: tzinfo, year: int) -> list[tuple[datetime, timedelta, timedelta]]:
    """(utc instant of first moment with new offset, offset_from, offset_to) within `year` (UTC)."""
    step = timedelta(hours=1)
    t = datetime(year, 1, 1, tzinfo=UTC)
    end = datetime(year + 1, 1, 1, tzinfo=UTC)
    prev = _utc_offset(zone, t)
    out = []
    while t < end:
        nt = t + step
        cur = _utc_offset(zone, nt)
        if cur != prev:
            lo, hi = t, nt
            while hi - lo > timedelta(seconds=1):
                mid = lo + (hi - lo) / 2
                mid = mid.replace(microsecond=0)
                if mid <= lo:
                    break
                if _utc_offset(zone, mid) == prev:
                    lo = mid
                else:
                    hi = mid
            out.append((hi, prev, _utc_offset(zone, hi)))
            prev = cur
        t = nt
    return out


def vtimezone(tzid: str, year: int) -> list[str]:
    """Unfolded VTIMEZONE lines (BEGIN..END) for `tzid`, derived from dateutil tz data,
    valid for events in `year`: STANDARD/DAYLIGHT blocks with yearly RRULEs computed
    from that year's actual transitions; single STANDARD block if no DST. "UTC" -> []
    (UTC times are written with Z instead)."""
    zone = get_tz(tzid)
    if zone is None or isinstance(zone, tzutc):
        return []
    lines = ["BEGIN:VTIMEZONE", f"TZID:{tzid}"]
    trans = _transitions(zone, year)
    if not trans:
        jan = datetime(year, 1, 1, tzinfo=UTC)
        off = _utc_offset(zone, jan)
        name = zone.tzname(jan.astimezone(zone)) or _fmt_offset(off)
        lines += [
            "BEGIN:STANDARD",
            "DTSTART:19700101T000000",
            f"TZOFFSETFROM:{_fmt_offset(off)}",
            f"TZOFFSETTO:{_fmt_offset(off)}",
            f"TZNAME:{name}",
            "END:STANDARD",
        ]
    for when_utc, off_from, off_to in trans:
        local = when_utc.replace(tzinfo=None) + off_from  # wall time before the change
        after = when_utc.astimezone(zone)
        dst = after.dst()
        kind = "DAYLIGHT" if (dst if dst is not None else off_to > off_from) else "STANDARD"
        dim = _calendar.monthrange(local.year, local.month)[1]
        nth = -1 if local.day > dim - 7 else (local.day - 1) // 7 + 1
        name = after.tzname() or _fmt_offset(off_to)
        lines += [
            f"BEGIN:{kind}",
            f"DTSTART:{local.strftime('%Y%m%dT%H%M%S')}",
            f"RRULE:FREQ=YEARLY;BYMONTH={local.month};BYDAY={nth}{_DOW[local.weekday()]}",
            f"TZOFFSETFROM:{_fmt_offset(off_from)}",
            f"TZOFFSETTO:{_fmt_offset(off_to)}",
            f"TZNAME:{name}",
            f"END:{kind}",
        ]
    lines.append("END:VTIMEZONE")
    return lines


# --------------------------------------------------------------------------- build


def _utc_stamp(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def _trigger(minutes: int) -> str:
    """Duration value for a VALARM TRIGGER `minutes` before start (0 -> "PT0M")."""
    if minutes == 0:
        return "PT0M"
    if minutes % 1440 == 0:
        return f"-P{minutes // 1440}D"
    if minutes % 60 == 0:
        return f"-PT{minutes // 60}H"
    return f"-PT{minutes}M"


def _clean_email(email: str) -> str:
    return re.sub(r"[\s\x00-\x1f\x7f\"<>;,:]", "", (email or "")).lower()


def _cn_param(name: str) -> str:
    """`;CN=...` parameter text ("" for an empty name). Double quotes and control characters are
    stripped; a value containing : ; or , is wrapped in quotes (RFC 5545 3.2)."""
    name = _CONTROL_RE.sub("", (name or "").replace("\r", " ").replace("\n", " ")).replace('"', "")
    name = name.strip()
    if not name:
        return ""
    if any(c in name for c in ":;,"):
        name = f'"{name}"'
    return f";CN={name}"


def organizer_line(org: Attendee) -> str:
    return f"ORGANIZER{_cn_param(org.name)}:mailto:{_clean_email(org.email)}"


def attendee_line(att: Attendee) -> str:
    return (f"ATTENDEE{_cn_param(att.name)};ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;"
            f"RSVP=TRUE:mailto:{_clean_email(att.email)}")


def build_event(ev: NewEvent, uid: str, dtstamp: datetime) -> str:
    """Full VCALENDAR text (CRLF line endings, folded) with optional VTIMEZONE + one VEVENT:
    UID, DTSTAMP/CREATED (UTC Z), DTSTART/DTEND (TZID=... local, or VALUE=DATE for
    all-day, or Z if tzid == "UTC"), SUMMARY, LOCATION/DESCRIPTION if non-empty,
    X-MAUBOT-CREATED-BY if set."""
    stamp = _utc_stamp(dtstamp)
    tz_lines: list[str] = []
    if ev.all_day:
        def d(x):
            return (x.date() if isinstance(x, datetime) else x).strftime("%Y%m%d")

        dtstart = f"DTSTART;VALUE=DATE:{d(ev.start)}"
        dtend = f"DTEND;VALUE=DATE:{d(ev.end)}"
    else:
        zone = get_tz(ev.tzid) if ev.tzid else None
        if zone is None or isinstance(zone, tzutc):
            dtstart = f"DTSTART:{_utc_stamp(ev.start)}"
            dtend = f"DTEND:{_utc_stamp(ev.end)}"
        else:
            s = ev.start if ev.start.tzinfo else ev.start.replace(tzinfo=zone)
            e = ev.end if ev.end.tzinfo else ev.end.replace(tzinfo=zone)
            s, e = s.astimezone(zone), e.astimezone(zone)
            tz_lines = vtimezone(ev.tzid, s.year - 1)
            fmt = "%Y%m%dT%H%M%S"
            dtstart = f"DTSTART;TZID={ev.tzid}:{s.strftime(fmt)}"
            dtend = f"DTEND;TZID={ev.tzid}:{e.strftime(fmt)}"
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", f"PRODID:{PRODID}", *tz_lines,
             "BEGIN:VEVENT", f"UID:{escape_text(uid)}", f"DTSTAMP:{stamp}", f"CREATED:{stamp}",
             dtstart, dtend, f"SUMMARY:{escape_text(ev.title)}"]
    if ev.location:
        lines.append(f"LOCATION:{escape_text(ev.location)}")
    if ev.description:
        lines.append(f"DESCRIPTION:{escape_text(ev.description)}")
    if ev.created_by:
        lines.append(f"X-MAUBOT-CREATED-BY:{escape_text(ev.created_by)}")
    if ev.rrule and ev.rrule.strip():
        rule = ev.rrule.strip()
        if rule.upper().startswith("RRULE:"):
            rule = rule[6:]
        lines.append(f"RRULE:{rule}")
    if ev.attendees and ev.organizer is not None:
        lines.append(organizer_line(ev.organizer))
        seen = {_clean_email(ev.organizer.email)}
        for att in ev.attendees:
            key = _clean_email(att.email)
            if key and key not in seen:
                seen.add(key)
                lines.append(attendee_line(att))
    for minutes in ev.reminders:
        if isinstance(minutes, bool) or not isinstance(minutes, int) or minutes < 0:
            continue
        lines += ["BEGIN:VALARM", "ACTION:DISPLAY", f"DESCRIPTION:{escape_text(ev.title)}",
                  f"TRIGGER:{_trigger(minutes)}", "END:VALARM"]
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(fold_line(x) for x in lines) + "\r\n"


# --------------------------------------------------------------------------- parse: low level

Prop = tuple[str, dict, str]


def _unfold(ics: str) -> list[str]:
    out: list[str] = []
    for raw in ics.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if raw[:1] in (" ", "\t") and out:
            out[-1] += raw[1:]
        elif raw.strip():
            out.append(raw)
    return out


def _parse_prop(line: str) -> Optional[Prop]:
    n = len(line)
    i = 0
    while i < n and line[i] not in ";:":
        i += 1
    if i >= n:
        return None
    name = line[:i].strip().upper()
    params: dict[str, str] = {}
    while i < n and line[i] == ";":
        i += 1
        j = i
        while j < n and line[j] not in "=;:":
            j += 1
        pname = line[i:j].strip().upper()
        buf: list[str] = []
        if j < n and line[j] == "=":
            j += 1
            quoted = False
            while j < n:
                c = line[j]
                if c == '"':
                    quoted = not quoted
                elif not quoted and c in ";:":
                    break
                else:
                    buf.append(c)
                j += 1
        params[pname] = "".join(buf)
        i = j
    if i >= n or line[i] != ":":
        return None
    return name, params, line[i + 1:]


def _components(ics: str) -> tuple[list[list[Prop]], list[list[Prop]]]:
    """Returns (vevents, vtimezones), each a list of that component's own properties
    (properties of nested components such as VALARM / STANDARD are excluded, except that each
    VALARM of a VEVENT adds one synthetic ("VALARM", TRIGGER params + X-ACTION, TRIGGER value)
    prop to its parent)."""
    vevents: list[list[Prop]] = []
    vtzs: list[list[Prop]] = []
    stack: list[tuple[str, list[Prop]]] = []
    for line in _unfold(ics):
        prop = _parse_prop(line)
        if prop is None:
            continue
        name, _params, value = prop
        if name == "BEGIN":
            stack.append((value.strip().upper(), []))
        elif name == "END":
            comp = value.strip().upper()
            idx = next((k for k in range(len(stack) - 1, -1, -1) if stack[k][0] == comp), None)
            if idx is None:
                continue
            del stack[idx + 1:]
            _, props = stack.pop()
            if comp == "VALARM" and stack and stack[-1][0] == "VEVENT":
                # synthetic ("VALARM", TRIGGER params, TRIGGER value) prop on the parent VEVENT;
                # value None when the alarm has no TRIGGER
                trig = _first(props, "TRIGGER")
                act = _first(props, "ACTION")
                tparams = dict(trig[1]) if trig else {}
                tparams["X-ACTION"] = act[2].strip().upper() if act else ""
                stack[-1][1].append(("VALARM", tparams, trig[2] if trig else None))
            if comp == "VEVENT":
                vevents.append(props)
            elif comp == "VTIMEZONE":
                vtzs.append(props)
        elif stack:
            stack[-1][1].append(prop)
    return vevents, vtzs


def _first(props: list[Prop], name: str) -> Optional[Prop]:
    for p in props:
        if p[0] == name:
            return p
    return None


def _text(props: list[Prop], name: str) -> str:
    p = _first(props, name)
    return _unescape_text(p[2]) if p else ""


def _iana_name(candidate: Optional[str]) -> Optional[str]:
    """A name get_tz accepts, tolerating libical-style '/prefix/.../Europe/Berlin' TZIDs."""
    if not candidate:
        return None
    candidate = candidate.strip()
    if get_tz(candidate) is not None:
        return candidate
    if "/" in candidate:
        segs = [s for s in candidate.split("/") if s]
        for k in (2, 1):
            if len(segs) >= k:
                alt = "/".join(segs[-k:])
                if get_tz(alt) is not None:
                    return alt
    return None


def iana_name(candidate: Optional[str]) -> Optional[str]:
    """Public alias of _iana_name."""
    return _iana_name(candidate)


def _vtz_map(vtzs: list[list[Prop]]) -> dict[str, str]:
    """TZID of an embedded VTIMEZONE -> IANA name derived from its X-LIC-LOCATION."""
    out: dict[str, str] = {}
    for props in vtzs:
        tzid = _first(props, "TZID")
        loc = _first(props, "X-LIC-LOCATION")
        if tzid and loc:
            name = _iana_name(loc[2])
            if name:
                out[tzid[2].strip()] = name
    return out


def _resolve_tz(tzid: Optional[str], vtz: dict[str, str], default_tz: tzinfo) -> tzinfo:
    if tzid:
        name = _iana_name(tzid) or vtz.get(tzid.strip())
        zone = get_tz(name)
        if zone is not None:
            return zone
    return default_tz


def _parse_dt(value: str, params: dict, vtz: dict[str, str], default_tz: tzinfo):
    """-> (date, True) or (aware datetime, False). Raises ValueError."""
    value = value.strip()
    if params.get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
        if not re.fullmatch(r"\d{8}", value):
            raise ValueError(value)
        return datetime.strptime(value, "%Y%m%d").date(), True
    m = re.fullmatch(r"(\d{8})T(\d{2})(\d{2})(\d{2})?(Z)?", value, re.I)
    if not m:
        raise ValueError(value)
    d = datetime.strptime(m.group(1), "%Y%m%d")
    dt = d.replace(hour=int(m.group(2)), minute=int(m.group(3)), second=int(m.group(4) or 0))
    if m.group(5):
        return dt.replace(tzinfo=UTC), False
    return dt.replace(tzinfo=_resolve_tz(params.get("TZID"), vtz, default_tz)), False


_DUR_RE = re.compile(
    r"([+-])?P(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", re.I)


def _parse_duration(value: str) -> timedelta:
    m = _DUR_RE.fullmatch(value.strip())
    if not m or not any(m.groups()[1:]):
        raise ValueError(value)
    w, d, h, mi, s = (int(x or 0) for x in m.groups()[1:])
    td = timedelta(weeks=w, days=d, hours=h, minutes=mi, seconds=s)
    return -td if m.group(1) == "-" else td


def _fix_rrule(rule: str, all_day: bool, zone: tzinfo) -> str:
    """dateutil insists UNTIL be UTC for aware DTSTART and naive for naive DTSTART."""
    parts = []
    for part in rule.strip().split(";"):
        if part.upper().startswith("UNTIL="):
            v = part[6:].strip()
            try:
                if all_day:
                    v = v.rstrip("Zz")
                elif not v.upper().endswith("Z"):
                    if re.fullmatch(r"\d{8}", v):
                        v += "T235959"
                    local = datetime.strptime(v[:15], "%Y%m%dT%H%M%S").replace(tzinfo=zone)
                    v = _utc_stamp(local)
            except ValueError:
                pass
            part = "UNTIL=" + v
        parts.append(part)
    return ";".join(parts)


# --------------------------------------------------------------------------- parse: events


@dataclass
class _Ev:
    uid: str
    summary: str
    location: str
    description: str
    start: object            # date or aware datetime
    end: object
    all_day: bool
    rrule: Optional[str]
    exdates: list = field(default_factory=list)   # list of (value, is_date)
    rid: Optional[tuple] = None                   # (value, is_date)
    cancelled: bool = False
    attendees: list = field(default_factory=list)  # emails
    reminders: list = field(default_factory=list)  # minutes before start
    other_alarms: int = 0


def _alarm_minutes(params: dict, value: Optional[str]) -> Optional[int]:
    """Minutes before start for a DISPLAY alarm with a relative TRIGGER at/before the start
    (RELATED absent or START) and at most 4 weeks before, else None (other ACTIONs such as
    EMAIL/AUDIO, absolute, RELATED=END, after start, too far ahead, unparseable)."""
    if params.get("X-ACTION", "DISPLAY") != "DISPLAY":
        return None
    if value is None or params.get("VALUE", "DURATION").upper() != "DURATION" \
            or params.get("RELATED", "START").upper() != "START":
        return None
    try:
        td = _parse_duration(value)
    except (ValueError, OverflowError):
        return None
    if td > timedelta(0):
        return None
    m = int(-td.total_seconds() / 60 + 0.5)
    return m if m <= 40320 else None  # agent.MAX_REMINDER_MINUTES


def _mailto_email(value: str) -> str:
    v = (value or "").strip()
    if v.lower().startswith("mailto:"):
        v = v[7:]
    return v.split("?", 1)[0].strip().lower()


def _as_dt(x, default_tz: tzinfo) -> datetime:
    if isinstance(x, datetime):
        return x
    return datetime.combine(x, time(), tzinfo=default_tz)


def _read_event(props: list[Prop], vtz: dict[str, str], default_tz: tzinfo,
                fallback_uid: str) -> Optional[_Ev]:
    ds = _first(props, "DTSTART")
    if ds is None:
        return None
    start, all_day = _parse_dt(ds[2], ds[1], vtz, default_tz)
    end = None
    de = _first(props, "DTEND")
    du = _first(props, "DURATION")
    if de is not None:
        end, end_is_date = _parse_dt(de[2], de[1], vtz, default_tz)
        if all_day and not end_is_date:
            end = end.astimezone(default_tz).date()
        elif not all_day and end_is_date:
            end = datetime.combine(end, time(), tzinfo=start.tzinfo)
    elif du is not None:
        try:
            end = start + _parse_duration(du[2])
        except OverflowError:
            end = None
    if end is None:
        end = start + timedelta(days=1) if all_day else start
    if all_day and end <= start:
        end = start + timedelta(days=1)
    if not all_day and end < start:
        end = start
    exdates = []
    for p in props:
        if p[0] == "EXDATE":
            for v in p[2].split(","):
                if v.strip():
                    try:
                        exdates.append(_parse_dt(v, p[1], vtz, default_tz))
                    except ValueError:
                        pass
    rid = None
    rp = _first(props, "RECURRENCE-ID")
    if rp is not None:
        rid = _parse_dt(rp[2], rp[1], vtz, default_tz)
    rr = _first(props, "RRULE")
    status = _first(props, "STATUS")
    mins: set[int] = set()
    other = 0
    for p in props:
        if p[0] == "VALARM":
            m = _alarm_minutes(p[1], p[2])
            if m is None:
                other += 1
            else:
                mins.add(m)
    return _Ev(
        uid=_text(props, "UID").strip() or fallback_uid,
        summary=_text(props, "SUMMARY"),
        location=_text(props, "LOCATION"),
        description=_text(props, "DESCRIPTION"),
        start=start, end=end, all_day=all_day,
        rrule=rr[2].strip() if rr and rr[2].strip() else None,
        exdates=exdates, rid=rid,
        cancelled=bool(status and status[2].strip().upper() == "CANCELLED"),
        attendees=[e for e in (_mailto_email(p[2]) for p in props if p[0] == "ATTENDEE") if e],
        reminders=sorted(mins), other_alarms=other,
    )


def _overlaps(s: datetime, e: datetime, ws: datetime, we: datetime) -> bool:
    if e > s:
        return s < we and e > ws
    return ws <= s < we  # zero-length


_SKIP_UNIT = {SECONDLY: timedelta(seconds=1), MINUTELY: timedelta(minutes=1),
              HOURLY: timedelta(hours=1), DAILY: timedelta(days=1), WEEKLY: timedelta(weeks=1)}


def _skip_ahead(rule, dtstart, target):
    """For COUNT-less rules of frequency WEEKLY or finer, move DTSTART forward by a whole
    number of INTERVALs so the recurrence grid is unchanged but iteration starts near
    `target` instead of years earlier (dateutil iterates one period at a time)."""
    unit = _SKIP_UNIT.get(rule._freq)
    if unit is None or rule._count is not None or target <= dtstart:
        return rule
    step = unit * (rule._interval or 1)
    k = (target - dtstart) // step - 1
    if k <= 0:
        return rule
    return rule.replace(dtstart=dtstart + step * k)


def _occurrences(ev: _Ev, ws: datetime, we: datetime, default_tz: tzinfo, budget=None):
    """Yield (start, end) of occurrences of a recurring event that can overlap [ws, we),
    skipping ahead instead of iterating from DTSTART. Does not filter by EXDATE.
    `budget` is a one-element list (shared iteration budget for the whole parse)."""
    if budget is None:
        budget = [_MAX_TOTAL_ITERATIONS]
    if ev.all_day:
        dtstart = datetime.combine(ev.start, time())
        dur = ev.end - ev.start
        zone = default_tz
    else:
        dtstart = ev.start
        dur = ev.end - ev.start
        zone = ev.start.tzinfo
    rs0 = rrulestr(_fix_rrule(ev.rrule, ev.all_day, zone), dtstart=dtstart, forceset=True)
    if ev.all_day:
        limit = we.astimezone(default_tz).replace(tzinfo=None)
        first = ws.astimezone(default_tz).replace(tzinfo=None) - dur
    else:
        limit = we
        first = ws.astimezone(zone) - dur
    rs = rruleset()
    for r in rs0._rrule:
        rs.rrule(_skip_ahead(r, dtstart, first))
    rs.rdate(dtstart)
    for n, occ in enumerate(rs.xafter(first, inc=True)):
        budget[0] -= 1
        if n >= _MAX_ITERATIONS or budget[0] < 0 or occ >= limit:
            return
        if ev.all_day:
            yield occ.date(), occ.date() + dur
        else:
            yield occ, occ + dur


def parse_events(ics: str, default_tz: tzinfo, window_start: datetime, window_end: datetime,
                 href: Optional[str] = None, calendar: str = "") -> list[EventInstance]:
    """Parse all VEVENTs in `ics` and return instances overlapping [window_start, window_end).
    Handles: line unfolding, params, DTSTART/DTEND/DURATION, VALUE=DATE, Z/UTC, TZID
    (resolved via tz.get_tz, then the embedded VTIMEZONE's X-LIC-LOCATION, else floating ->
    default_tz), RRULE expanded with dateutil.rrule within the window, EXDATE, and
    RECURRENCE-ID overrides replacing their master occurrence. Unescapes TEXT values.
    Never raises on odd input; skip unparseable events."""
    try:
        return _parse_events(ics, default_tz, window_start, window_end, href, calendar)
    except Exception:
        return []


def _parse_events(ics, default_tz, ws, we, href, calendar) -> list[EventInstance]:
    if ws.tzinfo is None:
        ws = ws.replace(tzinfo=default_tz)
    if we.tzinfo is None:
        we = we.replace(tzinfo=default_tz)
    vevents, vtzs = _components(ics or "")
    vtz = _vtz_map(vtzs)

    masters: list[_Ev] = []
    overrides: dict[str, list[_Ev]] = {}
    for i, props in enumerate(vevents):
        try:
            ev = _read_event(props, vtz, default_tz, f"__no_uid_{i}")
        except Exception:
            continue
        if ev is None:
            continue
        if ev.rid is not None:
            overrides.setdefault(ev.uid, []).append(ev)
        else:
            masters.append(ev)

    results: list[EventInstance] = []
    budget = [_MAX_TOTAL_ITERATIONS]

    master_rrule = {m.uid: m.rrule for m in masters if m.rrule}
    master_attendees = {m.uid: m.attendees for m in masters}

    def emit(ev: _Ev, start, end, recurring: bool, override: bool = False) -> None:
        uid = "" if ev.uid.startswith("__no_uid_") else ev.uid
        rule = (ev.rrule or master_rrule.get(ev.uid) or "") if recurring else ""
        results.append(EventInstance(
            uid=uid, summary=ev.summary, start=start, end=end, all_day=ev.all_day,
            location=ev.location, description=ev.description, recurring=recurring,
            href=href, calendar=calendar, rrule=rule,
            recurrence_id=ev.rid[0] if override and ev.rid else start, override=override,
            attendees=list(ev.attendees or master_attendees.get(ev.uid, [])),
            reminders=list(ev.reminders), other_alarms=ev.other_alarms))

    def in_window(start, end) -> bool:
        return _overlaps(_as_dt(start, default_tz), _as_dt(end, default_tz), ws, we)

    seen_uids = set()
    for ev in masters:
        seen_uids.add(ev.uid)
        if ev.cancelled:
            continue
        try:
            if not ev.rrule:
                if in_window(ev.start, ev.end):
                    emit(ev, ev.start, ev.end, False)
                continue
            skip_inst, skip_dates = set(), set()
            for o in overrides.get(ev.uid, []):
                val, is_date = o.rid
                if is_date:
                    skip_dates.add(val)
                else:
                    skip_inst.add(val)
                    skip_dates_local = val.astimezone(default_tz).date() if ev.all_day else None
                    if skip_dates_local:
                        skip_dates.add(skip_dates_local)
            ex_inst = {v for v, d in ev.exdates if not d}
            ex_dates = {v for v, d in ev.exdates if d}
            if ev.all_day:
                ex_dates |= {v.astimezone(default_tz).date() for v in ex_inst}
            count = 0
            try:
                for s, e in _occurrences(ev, ws, we, default_tz, budget):
                    if ev.all_day:
                        if s in ex_dates or s in skip_dates:
                            continue
                    else:
                        if (s in ex_inst or s in skip_inst or s.date() in ex_dates
                                or s.date() in skip_dates):
                            continue
                    if in_window(s, e):
                        emit(ev, s, e, True)
                        count += 1
                        if count >= _MAX_INSTANCES_PER_EVENT:
                            break
            except ValueError:
                # unusable RRULE: fall back to the master instance alone
                if not count and in_window(ev.start, ev.end):
                    emit(ev, ev.start, ev.end, True)
        except Exception:
            continue

    for uid, group in overrides.items():
        for o in group:
            if o.cancelled:
                continue
            try:
                if in_window(o.start, o.end):
                    emit(o, o.start, o.end, True, override=True)
            except Exception:
                continue

    results.sort(key=lambda i: (_as_dt(i.start, default_tz), i.summary))
    return results


def parse_vtimezone_tzid(vcal: str) -> Optional[str]:
    """Given CALDAV:calendar-timezone content (a VCALENDAR with one VTIMEZONE), return an
    IANA name usable by tz.get_tz: TZID if resolvable, else X-LIC-LOCATION, else None."""
    try:
        _, vtzs = _components(vcal or "")
    except Exception:
        return None
    for props in vtzs:
        for name in ("TZID", "X-LIC-LOCATION"):
            p = _first(props, name)
            if p:
                found = _iana_name(p[2])
                if found:
                    return found
    return None


# --------------------------------------------------------------------------- v0.2: recurrence

_WEEKDAYS = {"MO": "MO", "TU": "TU", "WE": "WE", "TH": "TH", "FR": "FR", "SA": "SA", "SU": "SU",
             "MON": "MO", "TUE": "TU", "WED": "WE", "THU": "TH", "FRI": "FR", "SAT": "SA",
             "SUN": "SU", "MONDAY": "MO", "TUESDAY": "TU", "WEDNESDAY": "WE",
             "THURSDAY": "TH", "FRIDAY": "FR", "SATURDAY": "SA", "SUNDAY": "SU",
             "TUES": "TU", "WEDS": "WE", "THUR": "TH", "THURS": "TH"}
_FREQS = ("DAILY", "WEEKLY", "MONTHLY", "YEARLY")


def _as_int(value, what: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{what} must be a whole number")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if isinstance(value, str) and re.fullmatch(r"\s*[+-]?\d+\s*", value):
        value = int(value)
    if not isinstance(value, int):
        raise ValueError(f"{what} must be a whole number")
    return value


def rrule_from_spec(spec: dict, start) -> str:
    """Structured recurrence from the LLM -> RRULE value (no "RRULE:" prefix).
    spec keys: freq ("daily"|"weekly"|"monthly"|"yearly", required), interval (int >= 1),
    by_weekday (list of "MO".."SU"; also accept "monday"/"mon", case-insensitive),
    by_monthday (list of ints 1..31 or -1..-31), count (int 1..1000), until ("YYYY-MM-DD",
    inclusive). count and until are mutually exclusive. `start` is the event's DTSTART (aware
    datetime or date): for timed events UNTIL is the end of that local day converted to UTC
    (YYYYMMDDTHHMMSSZ, per RFC 5545 when DTSTART has a TZID); for all-day UNTIL is a DATE.
    Raises ValueError with a short human message on invalid input."""
    if not isinstance(spec, dict):
        raise ValueError("recurrence must be an object")
    freq = str(spec.get("freq") or "").strip().upper()
    if freq not in _FREQS:
        raise ValueError("recurrence freq must be daily, weekly, monthly or yearly")
    parts = [f"FREQ={freq}"]

    interval = spec.get("interval")
    if interval is not None:
        interval = _as_int(interval, "interval")
        if interval < 1:
            raise ValueError("interval must be at least 1")
        if interval > 1:
            parts.append(f"INTERVAL={interval}")

    wd = spec.get("by_weekday")
    if wd:
        if isinstance(wd, str):
            wd = [wd]
        days: list[str] = []
        for w in wd:
            code = _WEEKDAYS.get(str(w).strip().upper())
            if code is None:
                raise ValueError(f"bad weekday {w!r}; use Mon..Sun")
            if code not in days:
                days.append(code)
        parts.append("BYDAY=" + ",".join(days))

    md = spec.get("by_monthday")
    if md:
        if isinstance(md, (int, str)):
            md = [md]
        if freq == "WEEKLY":
            raise ValueError("by_monthday cannot be used with weekly recurrence")
        nums: list[int] = []
        for m in md:
            n = _as_int(m, "by_monthday")
            if n == 0 or abs(n) > 31:
                raise ValueError("by_monthday values must be 1..31 or -1..-31")
            if n not in nums:
                nums.append(n)
        parts.append("BYMONTHDAY=" + ",".join(str(n) for n in nums))

    count = spec.get("count")
    until = spec.get("until")
    if count is not None and until:
        raise ValueError("use either count or until, not both")
    if count is not None:
        count = _as_int(count, "count")
        if not 1 <= count <= 1000:
            raise ValueError("count must be between 1 and 1000")
        parts.append(f"COUNT={count}")
    elif until:
        try:
            until_d = datetime.strptime(str(until).strip(), "%Y-%m-%d").date()
        except ValueError:
            raise ValueError("until must be a date like YYYY-MM-DD") from None
        if isinstance(start, datetime):
            if until_d < start.date():
                raise ValueError("until is before the event start")
            zone = start.tzinfo or UTC
            end_of_day = datetime.combine(until_d, time(23, 59, 59), tzinfo=zone)
            parts.append("UNTIL=" + _utc_stamp(end_of_day))
        else:
            if isinstance(start, date) and until_d < start:
                raise ValueError("until is before the event start")
            parts.append("UNTIL=" + until_d.strftime("%Y%m%d"))
    return ";".join(parts)


_DAY_LABEL = {"MO": "Mon", "TU": "Tue", "WE": "Wed", "TH": "Thu", "FR": "Fri", "SA": "Sat",
              "SU": "Sun"}
_UNIT = {"DAILY": "day", "WEEKLY": "week", "MONTHLY": "month", "YEARLY": "year"}
_MONTH_LABEL = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov",
                "Dec"]


def _ordinal(n: int) -> str:
    if n == -1:
        return "last"
    if n < 0:
        return f"{_ordinal(-n)} to last"
    suffix = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _describe_until(v: str, tz: Optional[tzinfo]) -> str:
    v = v.strip()
    if re.fullmatch(r"\d{8}", v):
        d = datetime.strptime(v, "%Y%m%d").date()
    else:
        dt = datetime.strptime(v[:15], "%Y%m%dT%H%M%S")
        if v.upper().endswith("Z"):
            if tz is not None:
                dt = dt.replace(tzinfo=UTC).astimezone(tz).replace(tzinfo=None)
            elif dt.hour < 12:
                # Our own timed UNTIL is local end-of-day in UTC; for zones west of UTC that
                # lands early the next UTC day, so show the previous day.
                dt -= timedelta(days=1)
        d = dt.date()
    return d.strftime("%a %Y-%m-%d")


def describe_rrule(rrule: str, tz: Optional[tzinfo] = None) -> str:
    """Human text for an RRULE value, e.g. "every 2 weeks on Mon, Wed until Sun 2027-03-01",
    "daily, 10 times", "monthly on day 15", "yearly". Never raises; falls back to the raw rule.
    `tz` (optional) is used to render a UTC UNTIL as a local date; without it a heuristic is used."""
    raw = rrule if isinstance(rrule, str) else ""
    try:
        rule = raw.strip()
        if rule.upper().startswith("RRULE:"):
            rule = rule[6:]
        kv: dict[str, str] = {}
        for part in rule.split(";"):
            if not part.strip():
                continue
            k, sep, v = part.partition("=")
            if not sep:
                raise ValueError(part)
            kv[k.strip().upper()] = v.strip()
        freq = kv["FREQ"].upper()
        if freq not in _UNIT:
            raise ValueError(freq)
        interval = int(kv.get("INTERVAL", "1"))
        if interval < 1:
            raise ValueError("interval")
        if interval == 1:
            text = {"DAILY": "daily", "WEEKLY": "weekly", "MONTHLY": "monthly",
                    "YEARLY": "yearly"}[freq]
        else:
            text = f"every {interval} {_UNIT[freq]}s"
        if kv.get("BYMONTH"):
            months = [_MONTH_LABEL[int(m) - 1] for m in kv["BYMONTH"].split(",")]
            text += " in " + ", ".join(months)
        if kv.get("BYDAY"):
            labels = []
            for d in kv["BYDAY"].split(","):
                m = re.fullmatch(r"([+-]?\d{1,2})?([A-Za-z]{2})", d.strip())
                if not m or m.group(2).upper() not in _DAY_LABEL:
                    raise ValueError(d)
                label = _DAY_LABEL[m.group(2).upper()]
                labels.append(f"{_ordinal(int(m.group(1)))} {label}" if m.group(1) else label)
            text += " on " + ", ".join(labels)
        if kv.get("BYMONTHDAY"):
            nums = [int(n) for n in kv["BYMONTHDAY"].split(",")]
            if len(nums) == 1 and nums[0] > 0:
                text += f" on day {nums[0]}"
            else:
                text += " on the " + ", ".join(
                    _ordinal(n) for n in nums) + " day"
        if "COUNT" in kv:
            n = int(kv["COUNT"])
            text += ", once" if n == 1 else f", {n} times"
        elif "UNTIL" in kv:
            text += " until " + _describe_until(kv["UNTIL"], tz)
        return text
    except Exception:
        return raw


# --------------------------------------------------------------------------- v0.2: editing


class _Block:
    """A BEGIN..END component in the unfolded line tree. children: str lines or _Blocks."""
    def __init__(self, begin: str):
        self.begin = begin
        self.children: list = []
        self.end: Optional[str] = None

    @property
    def name(self) -> str:
        return self.begin.split(":", 1)[1].strip().upper()

    def flatten(self, out: list[str]) -> None:
        out.append(self.begin)
        for c in self.children:
            if isinstance(c, _Block):
                c.flatten(out)
            else:
                out.append(c)
        if self.end is not None:
            out.append(self.end)


def _parse_tree(ics: str) -> _Block:
    root = _Block("BEGIN:ROOT")
    stack = [root]
    for line in _unfold(ics or ""):
        up = line.upper()
        if up.startswith("BEGIN:"):
            b = _Block(line)
            stack[-1].children.append(b)
            stack.append(b)
        elif up.startswith("END:") and len(stack) > 1:
            comp = line.split(":", 1)[1].strip().upper()
            idx = next((k for k in range(len(stack) - 1, 0, -1) if stack[k].name == comp), None)
            if idx is None:
                stack[-1].children.append(line)
                continue
            del stack[idx + 1:]
            stack.pop().end = line
        else:
            stack[-1].children.append(line)
    return root


def _flat(root: _Block) -> list[str]:
    out: list[str] = []
    for c in root.children:
        if isinstance(c, _Block):
            c.flatten(out)
        else:
            out.append(c)
    return out


def _render(root: _Block) -> str:
    return "\r\n".join(fold_line(x) for x in _flat(root)) + "\r\n"


def _walk_vevents(block: _Block):
    """Yield (parent, vevent) for every VEVENT, not descending into VEVENTs."""
    for c in list(block.children):
        if isinstance(c, _Block):
            if c.name == "VEVENT":
                yield block, c
            else:
                yield from _walk_vevents(c)


def _own(block: _Block) -> list[tuple[int, str, Prop]]:
    """(index in children, line, parsed prop) of the component's own property lines."""
    out = []
    for i, c in enumerate(block.children):
        if isinstance(c, str):
            p = _parse_prop(c)
            if p is not None:
                out.append((i, c, p))
    return out


def _find_master(root: _Block, uid: str) -> _Block:
    want = uid.strip()
    for _parent, ev in _walk_vevents(root):
        props = [p for _i, _l, p in _own(ev)]
        if _first(props, "RECURRENCE-ID") is None and \
                _text(props, "UID").strip() == want and want:
            return ev
    raise ValueError(f"event with UID {uid!r} not found")


def _head(line: str) -> str:
    """Property name plus raw params of a content line (everything before the value colon)."""
    quoted = False
    for i, ch in enumerate(line):
        if ch == '"':
            quoted = not quoted
        elif ch == ":" and not quoted:
            return line[:i]
    return line


def _set_prop(ev: _Block, name: str, value: Optional[str]) -> None:
    """Set (or with value None remove) an own text-ish property, keeping the first line's
    params; duplicates are dropped. Appends before END if absent."""
    idxs = [i for i, _l, p in _own(ev) if p[0] == name]
    if idxs:
        first = idxs[0]
        head = _head(ev.children[first])
        for i in reversed(idxs[1:]):
            del ev.children[i]
        if value is None:
            del ev.children[first]
        else:
            ev.children[first] = f"{head}:{value}"
    elif value is not None:
        ev.children.append(f"{name}:{value}")


def _bump(ev: _Block, dtstamp: datetime) -> None:
    seq = _first([p for _i, _l, p in _own(ev)], "SEQUENCE")
    try:
        n = int(seq[2].strip()) if seq else 0
    except ValueError:
        n = 0
    stamp = _utc_stamp(dtstamp)
    _set_prop(ev, "SEQUENCE", str(max(n, 0) + 1))
    _set_prop(ev, "LAST-MODIFIED", stamp)
    _set_prop(ev, "DTSTAMP", stamp)


def _dt_line(name: str, value, all_day: bool, tzname: Optional[str]) -> str:
    if all_day:
        d = value.date() if isinstance(value, datetime) else value
        return f"{name};VALUE=DATE:{d.strftime('%Y%m%d')}"
    if tzname is None:
        return f"{name}:{value.replace(tzinfo=None).strftime('%Y%m%dT%H%M%S')}"
    if tzname == "UTC":
        return f"{name}:{_utc_stamp(value)}"
    return f"{name};TZID={tzname}:{value.strftime('%Y%m%dT%H%M%S')}"


def _vtz_ids(root: _Block) -> set[str]:
    ids = set()
    for c in root.children:
        if isinstance(c, _Block):
            for sub in ([c] if c.name == "VTIMEZONE" else c.children):
                if isinstance(sub, _Block) and sub.name == "VTIMEZONE":
                    for line in sub.children:
                        if isinstance(line, str) and line.upper().startswith("TZID"):
                            p = _parse_prop(line)
                            if p and p[0] == "TZID":
                                ids.add(p[2].strip())
    return ids


def _ensure_vtimezone(root: _Block, vcal: _Block, tzid: str, year: int) -> None:
    if tzid in _vtz_ids(root) or get_tz(tzid) is None or get_tz(tzid) is UTC:
        return
    lines = vtimezone(tzid, year)
    if not lines:
        return
    sub = _parse_tree("\n".join(lines)).children[0]
    idx = next((i for i, c in enumerate(vcal.children)
                if isinstance(c, _Block) and c.name == "VEVENT"), len(vcal.children))
    vcal.children.insert(idx, sub)


def _owner(root: _Block, ev: _Block) -> _Block:
    for parent, e in _walk_vevents(root):
        if e is ev:
            return parent
    return root


def _attendee_blocks(root: _Block, uid: str) -> list[_Block]:
    want = uid.strip()
    return [ev for _p, ev in _walk_vevents(root)
            if _text([p for _i, _l, p in _own(ev)], "UID").strip() == want]


def _insert_prop(ev: _Block, line: str) -> None:
    """Insert a property line before the first nested component (or at the end)."""
    idx = next((i for i, c in enumerate(ev.children) if isinstance(c, _Block)), len(ev.children))
    ev.children.insert(idx, line)


def attendee_emails(ics: str, uid: str) -> list[str]:
    """ATTENDEE emails (lowercase) of the master VEVENT with this UID. ValueError if not found."""
    root = _parse_tree(ics)
    ev = _find_master(root, uid)
    return [e for e in (_mailto_email(p[2]) for _i, _l, p in _own(ev) if p[0] == "ATTENDEE") if e]


def organizer_emails(ics: str, uid: str) -> list[str]:
    """Distinct ORGANIZER addresses (lowercase, "mailto:" stripped, percent-decoded) on the master
    and every override of this UID. Empty if there is none. ValueError if the master is absent."""
    root = _parse_tree(ics)
    _find_master(root, uid)
    out: list[str] = []
    for block in _attendee_blocks(root, uid):
        for _i, _l, p in _own(block):
            if p[0] == "ORGANIZER":
                e = unquote(_mailto_email(p[2])).strip().lower()
                if e and e not in out:
                    out.append(e)
    return out


def _apply_attendees(ev: _Block, add: list, remove: set, organizer: Optional[Attendee]) -> bool:
    """Add/remove ATTENDEE lines on one VEVENT; returns True if anything changed."""
    own = _own(ev)
    existing = {}
    for i, _l, p in own:
        if p[0] == "ATTENDEE":
            existing[i] = _mailto_email(p[2])
    changed = False
    for i in sorted((i for i, e in existing.items() if e in remove), reverse=True):
        del ev.children[i]
        changed = True
    have = {e for i, e in existing.items() if e not in remove}
    added = False
    for att in add:
        key = _clean_email(att.email)
        if not key or key in have:
            continue
        have.add(key)
        _insert_prop(ev, attendee_line(att))
        added = changed = True
    org = next((p for _i, _l, p in _own(ev) if p[0] == "ORGANIZER"), None)
    if added and org is None and organizer is not None:
        _insert_prop(ev, organizer_line(organizer))
    return changed


def update_event(ics: str, uid: str, changes, dtstamp: datetime,
                 organizer: Optional[Attendee] = None) -> str:
    """Apply models.EventChanges to the MASTER VEVENT (no RECURRENCE-ID) with this UID and return
    the new VCALENDAR text. Preserve every other line and component verbatim (attendees, VALARMs,
    X- props, other VEVENTs/overrides, unknown params). Rewrites only the changed properties
    (SUMMARY/LOCATION/DESCRIPTION/DTSTART/DTEND; drops DURATION if DTEND is written). If start
    changes and changes.end is None, keep the original duration. Switching to/from all-day is
    supported. Adds a VTIMEZONE for a new tzid if not already present. Increments SEQUENCE
    (0 if absent), sets DTSTAMP and LAST-MODIFIED to dtstamp (UTC). Output is folded, CRLF.
    Raises ValueError if the UID (master) is not found.

    Notes: a tzid-only change relabels the wall-clock time in the new zone (same local time,
    new zone). Timed->all-day without an end spans ceil(duration in days) days (min 1);
    all-day->timed without a start uses 09:00 and, without an end, one hour; with no tzid
    (and none on the original) the result is written in UTC.

    Attendees (v0.3): changes.add_attendees are appended (deduplicated case-insensitively),
    changes.remove_attendees matched by email, on the master AND every override of this UID.
    ORGANIZER (from `organizer`) is added when the first attendee is added and none exists; it is
    never removed (even when the last attendee is). Other attendee lines
    keep all params verbatim. Adding attendees with no `organizer` raises ValueError.

    Reminders (v0.3.1): when changes.reminders is not None, every VALARM of the master AND of
    every override of this UID is removed and one VALARM per entry (minutes before start, as in
    build_event; DESCRIPTION = that VEVENT's SUMMARY after this update) is appended; [] just
    removes them. None leaves VALARMs untouched. Works on recurring series too."""
    root = _parse_tree(ics)
    ev = _find_master(root, uid)
    vcal = _owner(root, ev)
    own_props = [p for _i, _l, p in _own(ev)]
    vtz_map = _vtz_map(_components("\n".join(_flat(root)))[1])

    if changes.title is not None:
        _set_prop(ev, "SUMMARY", escape_text(changes.title))
    if changes.location is not None:
        _set_prop(ev, "LOCATION", escape_text(changes.location) or None)
    if changes.description is not None:
        _set_prop(ev, "DESCRIPTION", escape_text(changes.description) or None)

    _update_times(root, vcal, ev, own_props, vtz_map, changes, dtstamp)
    _bump(ev, dtstamp)
    bumped = {id(ev)}
    reminders = getattr(changes, "reminders", None)
    if reminders is not None:
        for block in _attendee_blocks(root, uid):
            _replace_alarms(block, reminders)
            if id(block) not in bumped:
                bumped.add(id(block))
                _bump(block, dtstamp)
    add = list(getattr(changes, "add_attendees", None) or [])
    remove = {_clean_email(e) for e in (getattr(changes, "remove_attendees", None) or [])}
    if add or remove:
        if add and organizer is None:
            raise ValueError("no organizer address known; cannot add attendees")
        for block in _attendee_blocks(root, uid):
            if _apply_attendees(block, add, remove, organizer) and id(block) not in bumped:
                bumped.add(id(block))
                _bump(block, dtstamp)
    return _render(root)


def _replace_alarms(ev: _Block, minutes: list[int]) -> None:
    """Drop every VALARM of one VEVENT and append DISPLAY alarms (same format as build_event).
    Raises ValueError on an unterminated VALARM (it would swallow the event's own properties)."""
    if any(isinstance(c, _Block) and c.name == "VALARM" and c.end is None for c in ev.children):
        raise ValueError("this event has a malformed alarm; edit its reminders in another app")
    ev.children[:] = [c for c in ev.children
                      if not (isinstance(c, _Block) and c.name == "VALARM")]
    summary = _first([p for _i, _l, p in _own(ev)], "SUMMARY")
    desc = summary[2] if summary else ""  # raw (already escaped) text
    for m in minutes:
        alarm = _Block("BEGIN:VALARM")
        alarm.children = ["ACTION:DISPLAY", f"DESCRIPTION:{desc}", f"TRIGGER:{_trigger(m)}"]
        alarm.end = "END:VALARM"
        ev.children.append(alarm)


def _strict_zone(tzid: str, vtz_map: dict[str, str]) -> tzinfo:
    """Zone for a TZID, or ValueError (never a silent UTC/default fallback)."""
    name = _iana_name(tzid) or vtz_map.get(tzid.strip())
    zone = get_tz(name)
    if zone is None:
        raise ValueError(f"unresolvable timezone {tzid!r}")
    return zone


def _is_recurring_props(props: list[Prop]) -> bool:
    return _first(props, "RRULE") is not None or _first(props, "RDATE") is not None


def master_tz_status(ics: str, uid: str) -> tuple[Optional[str], bool]:
    """(DTSTART's TZID or None, resolvable). Resolvable means every TZID used by the master
    (DTSTART, DTEND, EXDATE, RDATE) and its overrides' RECURRENCE-IDs maps to a known zone,
    directly or via the embedded VTIMEZONE's X-LIC-LOCATION. When something is unresolvable
    the returned TZID is the offending one. Raises ValueError if the master is not found."""
    root = _parse_tree(ics)
    ev = _find_master(root, uid)
    vtz_map = _vtz_map(_components("\n".join(_flat(root)))[1])
    own = [p for _i, _l, p in _own(ev)]
    ds = _first(own, "DTSTART")
    main = (ds[1].get("TZID") or None) if ds else None
    props = [p for p in own if p[0] in ("DTSTART", "DTEND", "EXDATE", "RDATE")]
    want = uid.strip()
    for _parent, other in _walk_vevents(root):
        if other is ev:
            continue
        op = [p for _i, _l, p in _own(other)]
        if _text(op, "UID").strip() == want:
            props += [p for p in op if p[0] == "RECURRENCE-ID"]
    for p in props:
        tzid = p[1].get("TZID")
        if tzid and not (_iana_name(tzid) or vtz_map.get(tzid.strip())):
            return tzid, False
    return main, True


def master_zone_name(ics: str, uid: str) -> Optional[str]:
    """Zone name for the master's DTSTART TZID, resolved the way edits resolve it: the TZID itself
    (libical '/prefix/.../Area/City' tolerated) or its embedded VTIMEZONE's X-LIC-LOCATION. None
    for floating/UTC/all-day DTSTART or an unresolvable TZID. ValueError if the master is absent."""
    root = _parse_tree(ics)
    ev = _find_master(root, uid)
    vtz_map = _vtz_map(_components("\n".join(_flat(root)))[1])
    ds = _first([p for _i, _l, p in _own(ev)], "DTSTART")
    tzid = (ds[1].get("TZID") or None) if ds else None
    if not tzid:
        return None
    return _iana_name(tzid) or _iana_name(vtz_map.get(tzid.strip()))


def has_attendees(ics: str, uid: str) -> bool:
    """True if the event (master or any override of this UID) has an ATTENDEE property, i.e. a
    meeting that other people were invited to. Raises ValueError if the master is not found."""
    root = _parse_tree(ics)
    _find_master(root, uid)
    want = uid.strip()
    for _parent, ev in _walk_vevents(root):
        props = [p for _i, _l, p in _own(ev)]
        if _text(props, "UID").strip() == want and _first(props, "ATTENDEE") is not None:
            return True
    return False


def ics_digest(ics: str) -> str:
    return hashlib.sha256((ics or "").encode("utf-8")).hexdigest()


def _shift_exclusions(root, ev, vtz_map, shift: timedelta, zone: Optional[tzinfo],
                      tzname: Optional[str]) -> None:
    """The master's DTSTART moved by the wall-clock `shift` (time of day only): shift its EXDATE
    values and the RECURRENCE-ID of its overrides by the same delta so excluded/overridden
    occurrences stay excluded/overridden. `zone`/`tzname`: the master's zone (None: floating)."""

    def fmt(x: datetime) -> str:
        if tzname == "UTC":
            return _utc_stamp(x.replace(tzinfo=UTC))
        return x.strftime("%Y%m%dT%H%M%S")

    def head(name: str) -> str:
        if tzname in (None, "UTC"):
            return name
        return f"{name};TZID={tzname}"

    def convert(line: str, prop) -> str:
        vals = []
        for v in prop[2].split(","):
            if not v.strip():
                continue
            val, is_date = _parse_dt(v, prop[1], vtz_map, zone or UTC)
            if is_date:
                return line  # a DATE exclusion on a timed series is unaffected by a time shift
            if zone is not None:
                val = val.astimezone(zone)
            vals.append(fmt(val.replace(tzinfo=None) + shift))
        return f"{head(prop[0])}:{','.join(vals)}" if vals else line

    for i, line, prop in _own(ev):
        if prop[0] == "EXDATE":
            ev.children[i] = convert(line, prop)
    uid = _text([p for _i, _l, p in _own(ev)], "UID").strip()
    for _parent, other in _walk_vevents(root):
        if other is ev:
            continue
        props = [p for _i, _l, p in _own(other)]
        if _first(props, "RECURRENCE-ID") is None or _text(props, "UID").strip() != uid:
            continue
        for i, line, prop in _own(other):
            if prop[0] == "RECURRENCE-ID":
                other.children[i] = convert(line, prop)


def _exclusion_values(root, ev, uid: str):
    """Yield (prop, raw value) for the master's EXDATEs and its overrides' RECURRENCE-IDs."""
    for _i, _line, prop in _own(ev):
        if prop[0] == "EXDATE":
            for v in prop[2].split(","):
                if v.strip():
                    yield prop, v.strip()
    for _parent, other in _walk_vevents(root):
        if other is ev:
            continue
        props = [p for _i, _l, p in _own(other)]
        if _first(props, "RECURRENCE-ID") is None or _text(props, "UID").strip() != uid:
            continue
        for p in props:
            if p[0] == "RECURRENCE-ID":
                yield p, p[2].strip()


def _is_floating_value(prop, value: str) -> Optional[bool]:
    """True: floating date-time; False: zoned/UTC date-time; None: a DATE value."""
    if prop[1].get("VALUE", "").upper() == "DATE" or re.fullmatch(r"\d{8}", value):
        return None
    return not (value.upper().endswith("Z") or prop[1].get("TZID"))


def _check_shift_safety(root, ev, uid: str, zone: Optional[tzinfo]) -> None:
    for prop, value in _exclusion_values(root, ev, uid):
        if prop[0] == "RECURRENCE-ID" and prop[1].get("RANGE", "").upper() == "THISANDFUTURE":
            raise ValueError("can't shift a series that has THISANDFUTURE overrides")
        if zone is None and _is_floating_value(prop, value) is False:
            raise ValueError("can't safely shift a floating-time series with zoned exclusions")


def _far_exclusion(root, ev, vtz_map, uid: str, start) -> Optional[date]:
    limit = start.date() + timedelta(days=5 * 366)
    best = None
    for prop, value in _exclusion_values(root, ev, uid):
        try:
            d, is_date = _parse_dt(value, prop[1], vtz_map, UTC)
        except ValueError:
            continue
        d = d if is_date else d.date()
        if d > limit and (best is None or d < best):
            best = d
    return best


def _occurrence_days(ics: str, uid: str, zone: Optional[tzinfo], start, now: datetime,
                     far: Optional[date]) -> list:
    """Occurrence days over several windows (one sorted list each): 5 years from DTSTART,
    now +/- 400 days, and ~2 years from 60 days before `far` (first exclusion >5y after DTSTART)."""
    ws = datetime.combine(start.date() - timedelta(days=2), time(), tzinfo=UTC)
    nd = now.astimezone(UTC).date() if now.tzinfo else now.date()
    windows = [(ws, ws + timedelta(days=5 * 366)),
               (datetime.combine(nd - timedelta(days=400), time(), tzinfo=UTC),
                datetime.combine(nd + timedelta(days=400), time(), tzinfo=UTC))]
    if far is not None:
        fs = datetime.combine(far - timedelta(days=60), time(), tzinfo=UTC)
        windows.append((fs, fs + timedelta(days=730)))
    out = []
    for a, b in windows:
        days = []
        for i in _parse_events(ics, zone or UTC, a, b, None, ""):
            if i.uid == uid:
                r = i.recurrence_id
                days.append(r.date() if isinstance(r, datetime) else r)
        out.append(sorted(days))
    return out


def _update_series_times(root, vcal, ev, own_props, vtz_map, ch, orig, orig_tzname,
                         dtstamp: datetime) -> None:
    """Time-of-day / duration edit of the master (recurring or not): DTSTART moves by the
    wall-clock `ch.shift` (its date never changes), DTEND = new DTSTART + new duration."""
    if orig.all_day:
        raise ValueError("cannot change the time of an all-day event")
    if ch.start is not None or ch.end is not None or ch.all_day or ch.tzid is not None:
        raise ValueError("shift/duration cannot be combined with start/end/timezone changes")
    if ch.shift is not None and _first(own_props, "RDATE") is not None:
        raise ValueError("series with explicit extra dates (RDATE) can't change time of day")
    if ch.duration is not None and ch.duration <= timedelta(0):
        raise ValueError("duration must be positive")
    if orig_tzname is None:
        zone: Optional[tzinfo] = None
    elif orig_tzname == "UTC":
        zone = UTC
    else:
        zone = _strict_zone(orig_tzname, vtz_map)
    o_start = orig.start.replace(tzinfo=None) if zone is None else orig.start.astimezone(zone).replace(tzinfo=None)
    o_end = orig.end.replace(tzinfo=None) if zone is None else orig.end.astimezone(zone).replace(tzinfo=None)
    shift = ch.shift or timedelta(0)
    n_start = o_start + shift
    if n_start.date() != o_start.date():
        raise ValueError("a series edit can't move the start to a different day")
    ds_idx, ds_line, _ds = next((i, l, p) for i, l, p in _own(ev) if p[0] == "DTSTART")
    de_old = [i for i, _l, p in _own(ev) if p[0] in ("DTEND", "DURATION")]
    if ch.duration is None and not de_old:
        n_end = None  # no explicit end originally: leave it implicit
    else:
        n_end = n_start + (ch.duration if ch.duration is not None else (o_end - o_start))

    before = None
    if _is_recurring_props(own_props) and shift:
        uid = _text(own_props, "UID").strip()
        _check_shift_safety(root, ev, uid, zone)
        far = _far_exclusion(root, ev, vtz_map, uid, o_start)
        before = _occurrence_days(_render(root), uid, zone, o_start, dtstamp, far)
        _shift_until(ev, o_start, shift, zone)
        _shift_exclusions(root, ev, vtz_map, shift, zone, orig_tzname)

    def aware(x):
        return x if zone is None else x.replace(tzinfo=zone)

    if shift:
        ev.children[ds_idx] = _dt_line("DTSTART", aware(n_start), False, orig_tzname)
    if ch.duration is not None or shift:
        for i in sorted(de_old, reverse=True):
            del ev.children[i]
        if n_end is not None:
            insert_at = min(de_old) if de_old else ds_idx + 1
            ev.children.insert(insert_at, _dt_line("DTEND", aware(n_end), False, orig_tzname))
    if before is not None:
        after = _occurrence_days(_render(root), uid, zone, o_start, dtstamp, far)
        if after != before:
            raise ValueError("this change would alter which days the series occurs on")


def _shift_until(ev, o_start: datetime, shift: timedelta, zone: Optional[tzinfo]) -> None:
    """A date-time UNTIL moves with the series only if it sits at/after the old start time of day
    and before the new one on its (local) day, i.e. it was the last occurrence's start. An
    end-of-day UNTIL, one before the slot, and any negative shift are left unchanged.
    `o_start`: the naive wall-clock old DTSTART in the master's zone."""
    old_tod = o_start.time()
    new_tod = (o_start + shift).time()
    for i, line, p in _own(ev):
        if p[0] != "RRULE":
            continue
        out = []
        for part in p[2].split(";"):
            k, _, v = part.partition("=")
            if k.upper() == "UNTIL":
                m = re.fullmatch(r"(\d{8}T\d{6})(Z?)", v.strip(), re.I)
                if m:
                    raw = datetime.strptime(m.group(1).upper(), "%Y%m%dT%H%M%S")
                    is_z = bool(m.group(2))
                    if is_z:
                        u = raw.replace(tzinfo=UTC)
                        if zone is not None:
                            u = u.astimezone(zone)
                        u = u.replace(tzinfo=None)
                    else:
                        u = raw
                    if old_tod <= u.time() < new_tod:
                        u = datetime.combine(u.date(), new_tod)
                        if is_z:
                            u = u.replace(tzinfo=zone or UTC).astimezone(UTC).replace(tzinfo=None)
                        part = f"{k}={u.strftime('%Y%m%dT%H%M%S')}{m.group(2)}"
            out.append(part)
        ev.children[i] = f"{_head(line)}:{';'.join(out)}"


def _update_times(root, vcal, ev, own_props, vtz_map, ch, dtstamp: datetime) -> None:
    ds = _first(own_props, "DTSTART")
    if ds is None:
        return
    orig = _read_event(own_props, vtz_map, UTC, "")
    if orig is None:
        return
    orig_all_day = orig.all_day
    dsval = ds[2].strip()
    if orig_all_day:
        orig_tzname = None
    elif dsval.upper().endswith("Z"):
        orig_tzname = "UTC"
    elif ds[1].get("TZID"):
        orig_tzname = ds[1]["TZID"]
    else:
        orig_tzname = None

    if ch.all_day is not None:
        new_all_day = ch.all_day
    elif ch.start is not None:
        new_all_day = not isinstance(ch.start, datetime)
    else:
        new_all_day = orig_all_day
    switch = new_all_day != orig_all_day
    tz_change = (not new_all_day and ch.tzid is not None and ch.tzid != orig_tzname)
    series_edit = ch.shift is not None or ch.duration is not None
    if not (ch.start is not None or ch.end is not None or switch or tz_change or series_edit):
        return
    if orig_tzname not in (None, "UTC"):
        _strict_zone(orig_tzname, vtz_map)  # ValueError rather than a silent UTC fallback
    if series_edit:
        _update_series_times(root, vcal, ev, own_props, vtz_map, ch, orig, orig_tzname, dtstamp)
        return
    if _is_recurring_props(own_props):
        raise ValueError("a recurring series can only change time of day or duration "
                         "(shift/duration), not its dates, timezone or all-day-ness")

    if ch.tzid is not None and not new_all_day and get_tz(ch.tzid) is None:
        raise ValueError(f"unknown timezone {ch.tzid!r}")

    def as_date(x):
        return x.date() if isinstance(x, datetime) else x

    o_start, o_end = orig.start, orig.end
    if new_all_day:
        if orig_all_day:
            sd = as_date(ch.start) if ch.start is not None else o_start
            if ch.end is not None:
                ed = as_date(ch.end)
            elif ch.start is not None:
                ed = sd + (o_end - o_start)
            else:
                ed = o_end
        else:
            sd = as_date(ch.start) if ch.start is not None else o_start.date()
            if ch.end is not None:
                ed = as_date(ch.end)
            else:
                span = o_end - o_start
                days = max(1, -(-span // timedelta(days=1)))
                ed = sd + timedelta(days=days)
        if ed <= sd:
            raise ValueError("end must be after start")
        s, e, tzname = sd, ed, None
    else:
        tzname = ch.tzid if ch.tzid is not None else orig_tzname
        if switch and tzname is None:
            tzname = "UTC"
        zone = None if tzname is None else (UTC if tzname == "UTC" else _strict_zone(tzname, vtz_map))

        def norm(x):
            if not isinstance(x, datetime):
                x = datetime.combine(x, time(9, 0))
            if zone is None:
                return x.replace(tzinfo=None)
            return x.astimezone(zone) if x.tzinfo else x.replace(tzinfo=zone)

        if switch:  # all-day -> timed
            s = norm(ch.start) if ch.start is not None else norm(o_start)
            e = norm(ch.end) if ch.end is not None else s + timedelta(hours=1)
        elif ch.start is not None:
            s = norm(ch.start)
            e = norm(ch.end) if ch.end is not None else s + (o_end - o_start)
        else:
            # tz-only change relabels the wall-clock time; otherwise only the end changes
            s = o_start.replace(tzinfo=zone)
            e = norm(ch.end) if ch.end is not None else o_end.replace(tzinfo=zone)
        if zone is None:
            s, e = s.replace(tzinfo=None), e.replace(tzinfo=None)
        if e < s:
            raise ValueError("end must not be before start")

    write_start = ch.start is not None or switch or tz_change
    if write_start:
        ds_line = _dt_line("DTSTART", s, new_all_day, tzname)
    de_line = _dt_line("DTEND", e, new_all_day, tzname)

    ds_idx = next(i for i, _l, p in _own(ev) if p[0] == "DTSTART")
    de_old = [i for i, _l, p in _own(ev) if p[0] in ("DTEND", "DURATION")]
    insert_at = min(de_old) if de_old else ds_idx + 1
    if write_start:
        ev.children[ds_idx] = ds_line
    # remove old DTEND/DURATION, then insert the new DTEND where the first one was
    for i in sorted(de_old, reverse=True):
        del ev.children[i]
    ev.children.insert(insert_at, de_line)

    if not new_all_day and tzname not in (None, "UTC"):
        _ensure_vtimezone(root, vcal, tzname, s.year - 1)


def add_exdate(ics: str, uid: str, occurrence, dtstamp: datetime) -> str:
    """Exclude one occurrence of the recurring master VEVENT with this UID: append an EXDATE line
    matching the master's DTSTART form (VALUE=DATE for all-day; TZID=... local time if DTSTART
    has a TZID; UTC Z if DTSTART is UTC; floating otherwise). `occurrence` is the instance start
    as returned by parse_events (aware datetime or date). Removes any RECURRENCE-ID override
    VEVENT for that occurrence. Increments SEQUENCE, sets DTSTAMP/LAST-MODIFIED. Raises
    ValueError if the UID is not found or the master has no RRULE."""
    tzid, ok = master_tz_status(ics, uid)
    if not ok:
        raise ValueError(f"unresolvable timezone {tzid!r}")
    root = _parse_tree(ics)
    ev = _find_master(root, uid)
    own = _own(ev)
    props = [p for _i, _l, p in own]
    rr = _first(props, "RRULE")
    if rr is None or not rr[2].strip():
        raise ValueError("event is not recurring")
    ds = _first(props, "DTSTART")
    if ds is None:
        raise ValueError("event has no DTSTART")
    vtz_map = _vtz_map(_components("\n".join(_flat(root)))[1])
    dsval = ds[2].strip()
    all_day = ds[1].get("VALUE", "").upper() == "DATE" or bool(re.fullmatch(r"\d{8}", dsval))

    fmt = "%Y%m%dT%H%M%S"
    start_dt, _ = _parse_dt(dsval, ds[1], vtz_map, UTC)
    if all_day:
        occ = occurrence.date() if isinstance(occurrence, datetime) else occurrence
        line = f"EXDATE;VALUE=DATE:{occ.strftime('%Y%m%d')}"
        match = lambda v: (v.date() if isinstance(v, datetime) else v) == occ  # noqa: E731
    else:
        if not isinstance(occurrence, datetime):
            occurrence = datetime.combine(occurrence, start_dt.timetz().replace(tzinfo=None),
                                          tzinfo=start_dt.tzinfo)
        if dsval.upper().endswith("Z"):
            line = f"EXDATE:{_utc_stamp(occurrence)}"
            inst = occurrence.astimezone(UTC)
        elif ds[1].get("TZID"):
            zone = _strict_zone(ds[1]["TZID"], vtz_map)
            local = occurrence.astimezone(zone) if occurrence.tzinfo else occurrence
            line = f"EXDATE;TZID={ds[1]['TZID']}:{local.strftime(fmt)}"
            inst = local.astimezone(UTC) if local.tzinfo else local.replace(tzinfo=UTC)
        else:
            naive = occurrence.replace(tzinfo=None)
            line = f"EXDATE:{naive.strftime(fmt)}"
            inst = naive.replace(tzinfo=UTC)
        match = lambda v: isinstance(v, datetime) and v.astimezone(UTC) == inst  # noqa: E731

    # drop the matching RECURRENCE-ID override(s)
    want_uid = _text(props, "UID").strip()
    for parent, other in list(_walk_vevents(root)):
        if other is ev:
            continue
        op = [p for _i, _l, p in _own(other)]
        rid = _first(op, "RECURRENCE-ID")
        if rid is None or _text(op, "UID").strip() != want_uid:
            continue
        try:
            val, _ = _parse_dt(rid[2], rid[1], vtz_map, UTC)
        except ValueError:
            continue
        if match(val):
            parent.children.remove(other)

    rr_idx = next(i for i, _l, p in own if p[0] == "RRULE")
    ev.children.insert(rr_idx + 1, line)
    _bump(ev, dtstamp)
    return _render(root)
