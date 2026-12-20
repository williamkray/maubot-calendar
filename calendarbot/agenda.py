"""Daily agenda posts (v0.2). Pure helpers; the bot wires the schedule loop. No LLM involved."""
from __future__ import annotations

import html
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Optional

from .models import EventInstance

_TIME_RE = re.compile(r"([0-9]{1,2}):([0-9]{2})")
_DAY_SECONDS = 24 * 3600
MAX_SCHEDULES = 8
_DAYS = ("today", "tomorrow")


@dataclass
class Schedule:
    """One agenda post: `time` (calendar tz) posts the agenda for `day` ('today'|'tomorrow').
    `rooms` / `include_empty` override the section-level values when not None."""
    time: time
    day: str = "today"
    rooms: Optional[list[str]] = None
    include_empty: Optional[bool] = None

    @property
    def key(self) -> str:
        return f"{self.time.strftime('%H:%M')}|{self.day}"


def parse_time(value: str) -> time:
    """"07:30" / "7:30" -> time(7, 30). Raise ValueError on garbage."""
    m = _TIME_RE.fullmatch(value.strip()) if isinstance(value, str) else None
    if m is None:
        raise ValueError(f"not an HH:MM time: {value!r}")
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        raise ValueError(f"time out of range: {value!r}")
    return time(hour, minute)


def parse_schedules(cfg: dict) -> tuple[list[Schedule], list[str]]:
    """Schedules from a daily_agenda config dict, plus warnings for skipped entries.
    Missing/null/empty `schedules` with a `time` present = legacy [{time, day: today}]; with
    no `schedules` key and no `time` = [{07:30, today}] (the pre-v0.4.1 default).
    Identical (time, day) entries are deduped; at most MAX_SCHEDULES are kept."""
    warnings: list[str] = []
    raw = cfg.get("schedules")
    if raw is not None and not isinstance(raw, list):
        warnings.append(f"schedules must be a list, got {raw!r}; ignoring it")
        raw = None
    if not raw:
        # Pre-v0.4.1 configs (no `schedules` key) behave as before: `time`, default 07:30.
        # A present-but-empty `schedules` with no `time` means no posts.
        legacy = cfg.get("time")
        if legacy in (None, "") and "schedules" not in cfg:
            legacy = "07:30"
        raw = [{"time": legacy, "day": "today"}] if legacy not in (None, "") else []
    out: list[Schedule] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            warnings.append(f"schedule #{i + 1} is not a mapping ({entry!r}); skipped")
            continue
        try:
            at = parse_time(entry.get("time"))
        except ValueError:
            warnings.append(f"schedule #{i + 1} has an invalid time {entry.get('time')!r}; "
                            "expected HH:MM; skipped")
            continue
        day_raw = entry.get("day")
        day = "today" if day_raw is None else str(day_raw).strip().lower()
        if day not in _DAYS:
            warnings.append(f"schedule #{i + 1} has an unknown day {day_raw!r}; expected "
                            "today or tomorrow; skipped")
            continue
        rooms = entry.get("rooms")
        if rooms is not None and not isinstance(rooms, list):
            warnings.append(f"schedule #{i + 1} rooms must be a list, got {rooms!r}; skipped")
            continue
        ie = entry.get("include_empty")
        if isinstance(ie, str):
            ie = ie.strip().lower() in ("true", "yes")
        elif ie is not None:
            ie = bool(ie)
        sch = Schedule(at, day, [str(r) for r in rooms] if rooms is not None else None, ie)
        if sch.key in seen:
            continue
        seen.add(sch.key)
        out.append(sch)
    if len(out) > MAX_SCHEDULES:
        warnings.append(f"more than {MAX_SCHEDULES} schedules; ignoring the extra ones")
        out = out[:MAX_SCHEDULES]
    return out, warnings


def _seconds(t: time) -> float:
    return t.hour * 3600 + t.minute * 60 + t.second + t.microsecond / 1_000_000


def is_due(now_local: datetime, at: time, last_posted: Optional[date],
           grace_minutes: int = 30) -> bool:
    """True if today's post is due: now_local.time() is within [at, at + grace) and
    last_posted != now_local.date(). (A restart long after `at` must not post late.)"""
    if last_posted == now_local.date():
        return False
    start = _seconds(at)
    # The window is clamped to the same calendar day; it never wraps past midnight.
    end = min(start + grace_minutes * 60, _DAY_SECONDS)
    return start <= _seconds(now_local.time()) < end


def day_window(day: date, tz: tzinfo) -> tuple[datetime, datetime]:
    """Aware [start, end) covering `day` in tz (handles DST-length days)."""
    start = datetime(day.year, day.month, day.day, tzinfo=tz)
    nxt = day + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
    return start, end


def _fmt_day(d: date) -> str:
    return d.strftime("%a %Y-%m-%d")


def _fmt_clock(dt: datetime, day: date) -> str:
    """HH:MM, or 'YYYY-MM-DD HH:MM' when dt falls on a different date than `day`."""
    if dt.date() != day:
        return dt.strftime("%Y-%m-%d %H:%M")
    return dt.strftime("%H:%M")


def _all_day_label(start: date, end: date, day: date) -> str:
    last = max(end - timedelta(days=1), start)  # end is exclusive
    if start == day and last == day:
        return "all day"
    if start == last:
        return f"all day {start.isoformat()}"
    return f"all day {start.isoformat()}–{last.isoformat()}"


def render_agenda(day: date, events: list[EventInstance], tz: tzinfo,
                  include_empty: bool = True, label: str = "") -> Optional[tuple[str, str]]:
    """(plain, html) agenda for `day`: header "📅 Agenda for Thu 2026-12-17", all-day events
    first ("all day"), then timed events sorted by start as "HH:MM–HH:MM Title — Location"
    (times in tz; events spanning midnight show the date). Calendar name in parentheses when
    events come from more than one calendar. Recurring events marked 🔁. HTML-escape all
    event text. Returns None if no events and not include_empty; otherwise the empty text is
    "Nothing scheduled.". With `label` (e.g. "tomorrow") the header is
    "📅 Agenda for tomorrow, Sat 2026-12-19"; without it the format is unchanged."""
    if not events and not include_empty:
        return None

    header = f"📅 Agenda for {label + ', ' if label else ''}{_fmt_day(day)}"
    multi_cal = len({e.calendar for e in events}) > 1

    all_day = sorted((e for e in events if e.all_day), key=lambda e: (e.summary, e.uid))
    timed = sorted((e for e in events if not e.all_day),
                   key=lambda e: (e.start.astimezone(timezone.utc), e.summary, e.uid))

    rows: list[tuple[str, str]] = []  # (plain, html) per event line
    for e in all_day:
        label = _all_day_label(e.start, e.end, day)
        rows.append(_row(label, e, multi_cal))
    for e in timed:
        s = e.start.astimezone(tz)
        en = e.end.astimezone(tz)
        label = f"{_fmt_clock(s, day)}–{_fmt_clock(en, day)}"
        rows.append(_row(label, e, multi_cal))

    if not rows:
        plain = f"{header}\nNothing scheduled."
        body = "Nothing scheduled."
        return plain, f"<b>{html.escape(header)}</b><br>{html.escape(body)}"

    plain = "\n".join([header] + [p for p, _ in rows])
    html_out = "<br>".join([f"<b>{html.escape(header)}</b>"] + [h for _, h in rows])
    return plain, html_out


def _row(label: str, e: EventInstance, multi_cal: bool) -> tuple[str, str]:
    title = e.summary.strip() or "(no title)"
    recur = " 🔁" if e.recurring else ""
    cal = f" ({e.calendar})" if multi_cal and e.calendar else ""
    loc = f" — {e.location.strip()}" if e.location and e.location.strip() else ""
    plain = f"{label}{recur} {title}{cal}{loc}"
    h = (f"{html.escape(label)}{recur} {html.escape(title)}"
         f"{html.escape(cal)}{html.escape(loc)}")
    return plain, h
