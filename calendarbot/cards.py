"""Pure helpers for proposal cards, reaction/text confirmation parsing, name matching."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from html import escape
from typing import Optional

from .models import EventInstance, Proposal
from .tz import get_tz

FOOTER = "React 👍 to add, ❌ to cancel (or reply yes/no)."
MAX_CONFLICTS = 5
MAX_DESC_CARD = 300

_CONFIRM_KEYS = {"👍", "✅", "✔", "👌"}
_CANCEL_KEYS = {"❌", "👎", "🚫"}
_CONFIRM_TEXT = {"yes", "y", "yep", "confirm", "add it", "do it", "👍"}
_CANCEL_TEXT = {"no", "n", "nope", "cancel", "❌", "👎"}


def normalize_reaction(key: Optional[str]) -> Optional[str]:
    if not key:
        return None
    key = key.replace("️", "")
    key = "".join(ch for ch in key if not "\U0001F3FB" <= ch <= "\U0001F3FF").strip()
    if key in _CONFIRM_KEYS:
        return "confirm"
    if key in _CANCEL_KEYS:
        return "cancel"
    return None


def mention_regex(name: str) -> "re.Pattern[str]":
    """Matches the bot's name as a standalone word, optionally prefixed with @."""
    return re.compile(r"(^|[\s>])(@)?" + re.escape(name) + r"([ :,.!?]|$)", re.IGNORECASE)


def strip_mention(text: str, name: str) -> str:
    """Remove a leading "@Name"/"Name" followed by optional punctuation."""
    if not name:
        return text
    return re.sub(r"^\s*@?" + re.escape(name) + r"\s*[:,]?\s*", "", text, count=1,
                  flags=re.IGNORECASE)


def parse_yes_no(text: str, bot_name: str = "") -> Optional[str]:
    """Whole-message yes/no. Strips a leading bot-name mention ("Calendar Agent: yes")."""
    if not text:
        return None
    t = strip_mention(text, bot_name).strip().lower().replace("️", "")
    t = t.rstrip(".!")
    t = re.sub(r"\s+", " ", t)
    if t in _CONFIRM_TEXT:
        return "confirm"
    if t in _CANCEL_TEXT:
        return "cancel"
    return None


# ----------------------------------------------------------------------------- rendering

def _d(v) -> str:
    return v.strftime("%a %Y-%m-%d")


def _t(v: datetime) -> str:
    return v.strftime("%H:%M")


def _range(start: datetime, end: datetime) -> str:
    if start.date() == end.date():
        return f"{_d(start)} {_t(start)}–{_t(end)}"
    return f"{_d(start)} {_t(start)} – {_d(end)} {_t(end)}"


def _when(p: Proposal, cal_tz_name: str) -> str:
    ev = p.event
    if ev.all_day:
        s = ev.start.date() if isinstance(ev.start, datetime) else ev.start
        e = ev.end.date() if isinstance(ev.end, datetime) else ev.end
        last = e - timedelta(days=1)
        if last > s:
            return f"{_d(s)} – {_d(last)} (all day)"
        return f"{_d(s)} (all day)"
    tzid = ev.tzid or cal_tz_name
    zone = get_tz(tzid)
    s, e = ev.start, ev.end
    if zone is not None:
        s, e = s.astimezone(zone), e.astimezone(zone)
    text = f"{_range(s, e)} ({tzid})"
    cal_zone = get_tz(cal_tz_name)
    if cal_zone is not None and tzid != cal_tz_name:
        cs, ce = s.astimezone(cal_zone), e.astimezone(cal_zone)
        text += f" = {_range(cs, ce)} ({cal_tz_name})"
    return text


def _conflict_line(c: EventInstance) -> str:
    if c.all_day:
        return f"{c.summary} (all day {_d(c.start)})"
    return f"{c.summary} ({_d(c.start)} {_t(c.start)}–{_t(c.end)})"


def _lines(p: Proposal, cal_tz_name: str) -> tuple[str, list[str], list[str]]:
    """(title, detail lines, conflict lines)"""
    lines = [_when(p, cal_tz_name)]
    if p.event.location:
        lines.append(f"📍 {p.event.location}")
    desc = (p.event.description or "").strip()
    if desc:
        if len(desc) > MAX_DESC_CARD:
            desc = desc[:MAX_DESC_CARD].rstrip() + "… (truncated)"
        lines.append(f"📝 {desc}")
    lines.append(f"Calendar: {p.calendar.name}")
    conflicts = [_conflict_line(c) for c in p.conflicts[:MAX_CONFLICTS]]
    extra = len(p.conflicts) - MAX_CONFLICTS
    if extra > 0:
        conflicts.append(f"…and {extra} more")
    return p.event.title, lines, conflicts


def _render(p: Proposal, cal_tz_name: str, tail: str) -> tuple[str, str]:
    title, lines, conflicts = _lines(p, cal_tz_name)
    plain = [f"📅 {title}", *lines]
    html = [f"📅 <b>{escape(title)}</b>", *(escape(x) for x in lines)]
    if conflicts:
        plain.append("⚠️ Conflicts with:")
        plain += [f"- {c}" for c in conflicts]
        html.append("⚠️ Conflicts with:<ul>" + "".join(f"<li>{escape(c)}</li>" for c in conflicts)
                    + "</ul>")
    if tail:
        plain.append(tail)
        html.append(escape(tail))
    return "\n".join(plain), "<br>".join(html).replace("</ul><br>", "</ul>")


def render_card(proposal: Proposal, cal_tz_name: str) -> tuple[str, str]:
    return _render(proposal, cal_tz_name, FOOTER)


def render_card_final(proposal: Proposal, status_line: str, cal_tz_name: str = "UTC") -> tuple[str, str]:
    """Card text after confirm/cancel/expiry/error: no footer, status line at the end."""
    return _render(proposal, cal_tz_name, status_line)
