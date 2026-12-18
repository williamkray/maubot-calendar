"""Minimal hand-rolled iCalendar (RFC 5545) support. No `icalendar` package available.
See SPEC.md §3.6, §3.7."""
from __future__ import annotations

import calendar as _calendar
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, tzinfo
from typing import Optional

from dateutil.rrule import DAILY, HOURLY, MINUTELY, SECONDLY, WEEKLY, rrulestr, rruleset
from dateutil.tz import tzutc

from .models import EventInstance, NewEvent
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
    (properties of nested components such as VALARM / STANDARD are excluded)."""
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
        delta = _parse_duration(du[2])
        end = start + delta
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
    return _Ev(
        uid=_text(props, "UID").strip() or fallback_uid,
        summary=_text(props, "SUMMARY"),
        location=_text(props, "LOCATION"),
        description=_text(props, "DESCRIPTION"),
        start=start, end=end, all_day=all_day,
        rrule=rr[2].strip() if rr and rr[2].strip() else None,
        exdates=exdates, rid=rid,
        cancelled=bool(status and status[2].strip().upper() == "CANCELLED"),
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

    def emit(ev: _Ev, start, end, recurring: bool) -> None:
        uid = "" if ev.uid.startswith("__no_uid_") else ev.uid
        results.append(EventInstance(
            uid=uid, summary=ev.summary, start=start, end=end, all_day=ev.all_day,
            location=ev.location, description=ev.description, recurring=recurring,
            href=href, calendar=calendar))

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
                    emit(o, o.start, o.end, True)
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
