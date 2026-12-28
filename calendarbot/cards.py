"""Pure helpers for proposal cards, reaction/text confirmation parsing, name matching."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from html import escape
from typing import Optional

from .ical import describe_rrule
from .models import EventInstance, Proposal
from .tz import get_tz

FOOTER = "React 👍 to add, ❌ to cancel (or reply yes/no)."
FOOTER_CONFIRM = "React 👍 to confirm, ❌ to cancel (or reply yes/no)."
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


def _when_parts(all_day: bool, start, end, tzid: Optional[str], cal_tz_name: str) -> str:
    if all_day:
        s = start.date() if isinstance(start, datetime) else start
        e = end.date() if isinstance(end, datetime) else end
        last = e - timedelta(days=1)
        if last > s:
            return f"{_d(s)} – {_d(last)} (all day)"
        return f"{_d(s)} (all day)"
    tzid = tzid or cal_tz_name
    zone = get_tz(tzid)
    s, e = start, end
    if zone is not None:
        s, e = s.astimezone(zone), e.astimezone(zone)
    text = f"{_range(s, e)} ({tzid})"
    cal_zone = get_tz(cal_tz_name)
    if cal_zone is not None and tzid != cal_tz_name:
        cs, ce = s.astimezone(cal_zone), e.astimezone(cal_zone)
        text += f" = {_range(cs, ce)} ({cal_tz_name})"
    return text


def _when(p: Proposal, cal_tz_name: str) -> str:
    ev = p.event
    return _when_parts(ev.all_day, ev.start, ev.end, ev.tzid, cal_tz_name)


def _when_before(b: EventInstance, cal_tz_name: str) -> str:
    return _when_parts(b.all_day, b.start, b.end, None, cal_tz_name)


def _reminder(minutes: int) -> str:
    if minutes == 0:
        return "at the start"
    if minutes % 1440 == 0:
        n, unit = minutes // 1440, "day"
    elif minutes % 60 == 0:
        n, unit = minutes // 60, "hour"
    else:
        return f"{minutes} min before"
    return f"{n} {unit}{'s' if n != 1 else ''} before"


def _cal_zone(cal_tz_name: str):
    return get_tz(cal_tz_name)


def _rrule_text(rrule: str, cal_tz_name: str) -> str:
    return describe_rrule(rrule, _cal_zone(cal_tz_name))


def _clip(text: str) -> str:
    text = (text or "").strip()
    if len(text) > MAX_DESC_CARD:
        text = text[:MAX_DESC_CARD].rstrip() + f"… (+{len(text) - MAX_DESC_CARD} more chars)"
    return text


def _who(a) -> str:
    return f"{a.name} <{a.email}>" if getattr(a, "name", "") else a.email


MAX_LISTED = 10


def _safe_email(e: str) -> str:
    """Values from the stored event are untrusted: show only well-formed addresses."""
    from .agent import EMAIL_RE  # late import (agent imports this module)
    return e if len(e) <= 254 and EMAIL_RE.fullmatch(e) else "(unparseable address)"


def _email_list(emails: list[str]) -> str:
    out = ", ".join(_safe_email(e) for e in emails[:MAX_LISTED])
    return out + (f", +{len(emails) - MAX_LISTED} more" if len(emails) > MAX_LISTED else "")


def _attendee_lines(added: list, removed: list[str], organizer=None,
                    verified: bool = True) -> list[str]:
    """Card lines for attendee changes; `added` are models.Attendee, `removed` emails.
    `organizer` (models.Attendee) is shown as the sender of the invitations."""
    lines: list[str] = []
    if added and not removed:
        lines.append("👥 Attendees: " + ", ".join(_who(a) for a in added))
    elif added or removed:
        parts = []
        if added:
            parts.append("+ " + ", ".join(_who(a) for a in added))
        if removed:
            parts.append("− " + ", ".join(removed))
        lines.append("👥 " + " · ".join(parts))
    if added:
        line = "📧 Your calendar server will email invitations to: " \
               + ", ".join(a.email for a in added)
        if organizer is not None and organizer.email:
            line += f" (sent as {organizer.email})"
            if not verified:
                line += " ⚠️ organizer address not confirmed by the server"
        lines.append(line)
    if removed:
        lines.append("📧 Your calendar server will email cancellations to: " + ", ".join(removed))
    return lines


def _conflict_line(c: EventInstance, target=None, zone=None) -> str:
    """`target`: the proposal's Calendar; conflicts on another calendar get "(on X)" (compared by
    URL when both are known, else by name). `zone`: show timed conflicts in this tz (the card's
    own zone) instead of the conflicting event's stored zone (e.g. UTC for many invitations)."""
    t_url, t_name = (getattr(target, "url", "") or ""), (getattr(target, "name", "") or "")
    other = (c.calendar_url != t_url) if (c.calendar_url and t_url) else \
        bool(t_name) and c.calendar != t_name
    where = f" (on {c.calendar})" if c.calendar and other else ""
    if c.all_day:
        return f"{c.summary} (all day {_d(c.start)}){where}"
    s, e = c.start, c.end
    if zone is not None and isinstance(s, datetime) and s.tzinfo and isinstance(e, datetime) and e.tzinfo:
        s, e = s.astimezone(zone), e.astimezone(zone)
    return f"{c.summary} ({_d(s)} {_t(s)}–{_t(e)}){where}"


def _card_zone(p: Proposal):
    st = p.event.start if p.event is not None else None
    if isinstance(st, datetime) and st.tzinfo:
        return st.tzinfo
    return get_tz(p.event.tzid) if p.event is not None and p.event.tzid else None


def _conflicts(p: Proposal) -> list[str]:
    zone = _card_zone(p)
    conflicts = [_conflict_line(c, p.calendar, zone) for c in p.conflicts[:MAX_CONFLICTS]]
    extra = len(p.conflicts) - MAX_CONFLICTS
    if extra > 0:
        conflicts.append(f"…and {extra} more")
    return conflicts


def _lines(p: Proposal, cal_tz_name: str, organizer=None, verified: bool = True
           ) -> tuple[str, str, list[str], list[str]]:
    """(heading prefix, title, detail lines, conflict lines). Dispatches on p.action."""
    if p.action in ("update", "delete") and (p.before is not None or p.action == "delete"):
        prefix, title, lines, conflicts = (_update_lines if p.action == "update"
                                           else _delete_lines)(p, cal_tz_name, organizer, verified)
        if p.has_attendees and not any(x.startswith("Also notified") for x in lines):
            who = _email_list(list(p.existing_attendees))
            text = "👥 Meeting with attendees; your calendar server may email" \
                   + (f": {who}" if who else " them")
            lines.insert(len(lines) - 1 if lines and lines[-1].startswith("Calendar:") else len(lines),
                         text)

        return prefix, title, lines, conflicts
    lines = [_when(p, cal_tz_name)]
    if p.event.rrule:
        lines.append(f"🔁 {_rrule_text(p.event.rrule, cal_tz_name)}")
    for m in p.event.reminders:
        lines.append(f"⏰ {_reminder(m)}")
    if p.event.location:
        lines.append(f"📍 {p.event.location}")
    desc = _clip(p.event.description)
    if desc:
        lines.append(f"📝 {desc}")
    lines += _attendee_lines(list(p.event.attendees), [], p.event.organizer or organizer,
                             verified)
    lines.append(f"Calendar: {p.calendar.name}")
    return "📅 ", p.event.title, lines, _conflicts(p)


def _tod(start: datetime, end: datetime) -> str:
    """Time-of-day range of a series occurrence: 09:00–09:30 (+1d when the end is later)."""
    text = f"{_t(start)}–{_t(end)}"
    days = (end.date() - start.date()).days
    return text + (f" (+{days}d)" if days > 0 else "")


def series_change_text(p: Proposal, cal_tz_name: str) -> str:
    """Time-of-day change of a recurring update, e.g. "09:00–09:30 → 09:30–10:15 America/Denver
    (entire series, every week on Mon)"; "" when the time of day is unchanged."""
    b, ev = p.before, p.event
    if b is None or b.all_day or ev.all_day:
        return ""
    old, new = _tod(b.start, b.end), _tod(ev.start, ev.end)
    if old == new:
        return ""
    tz = f" {ev.tzid}" if ev.tzid and ev.tzid != cal_tz_name else ""
    return f"{old} → {new}{tz} ({_series_note(b, cal_tz_name)})"


def _series_note(b: EventInstance, cal_tz_name: str) -> str:
    rr = (b.rrule or "").strip()
    return f"entire series, {_rrule_text(rr, cal_tz_name)}" if rr else "entire series"


def _update_lines(p: Proposal, cal_tz_name: str, organizer=None, verified: bool = True) -> tuple[str, str, list[str], list[str]]:
    b, ev, ch = p.before, p.event, p.changes
    lines: list[str] = []
    noted = False
    if ch is not None and ch.title is not None and ch.title.strip() != b.summary:
        lines.append(f"Title: {b.summary} → {ch.title.strip()}")
    if b.recurring:
        change = series_change_text(p, cal_tz_name)
        if change:
            lines.append(f"🕒 {change}")
            noted = True
    else:
        old_when, new_when = _when_before(b, cal_tz_name), _when(p, cal_tz_name)
        if old_when != new_when:
            lines.append(f"🕒 {old_when} → {new_when}")
    if ch is not None and ch.location is not None and ch.location != (b.location or ""):
        lines.append(f"📍 {b.location or '(none)'} → {ch.location or '(none)'}")
    if ch is not None and ch.description is not None and \
            ch.description.strip() != (b.description or "").strip():
        new_desc = ch.description.strip()  # shown in full (already capped by validation)
        lines.append(f"📝 {_clip(b.description) or '(none)'} → {new_desc or '(none)'}")
    if ch is not None and ch.reminders is not None:
        new = ", ".join(_reminder(m) for m in ch.reminders) or "none"
        was = f" (was: {', '.join(_reminder(m) for m in b.reminders)})" if b.reminders else ""
        lines.append(f"⏰ Reminders: {new}{was}")
        if b.other_alarms > 0:
            lines.append(f"⚠️ {b.other_alarms} other alarm(s) set elsewhere will be replaced")
    if ch is not None:
        lines += _attendee_lines(list(ch.add_attendees or []), list(ch.remove_attendees or []),
                                 organizer, verified)
        if p.existing_attendees and (ch.add_attendees or ch.remove_attendees):
            gone = {e.lower() for e in (ch.remove_attendees or [])}
            others = [e for e in p.existing_attendees if e.lower() not in gone]
            if others:
                lines.append("Also notified: " + _email_list(others))
    if not lines:
        lines.append("(no visible change)")
    if b.recurring and not noted:
        lines.append(f"({_series_note(b, cal_tz_name)})")
    lines.append(f"Calendar: {p.calendar.name}")
    return "✏️ Edit: ", b.summary, lines, _conflicts(p)


def _delete_lines(p: Proposal, cal_tz_name: str, organizer=None, verified: bool = True) -> tuple[str, str, list[str], list[str]]:
    b = p.before
    title = b.summary if b is not None else p.event.title
    lines = [_when_before(b, cal_tz_name) if b is not None else _when(p, cal_tz_name)]
    recurring = bool(p.target and p.target.recurring) or bool(b and b.recurring)
    if recurring:
        if p.scope == "occurrence":
            occ = p.target.occurrence if p.target and p.target.occurrence is not None \
                else (b.start if b else p.event.start)
            if b is not None and b.override:
                occ = b.start  # an individually changed occurrence: show where it actually is
            if isinstance(occ, datetime):
                zone = _cal_zone(cal_tz_name)
                if zone is not None and occ.tzinfo is not None:
                    occ = occ.astimezone(zone)
            lines.append(f"only {_d(occ)}")
        else:
            rr = (b.rrule if b else "") or ""
            lines.append(f"entire series ({_rrule_text(rr, cal_tz_name)})" if rr
                         else "entire series")
    if b is not None and b.location:
        lines.append(f"📍 {b.location}")
    lines.append(f"Calendar: {p.calendar.name}")
    return "🗑 Delete: ", title, lines, []


def _render(p: Proposal, cal_tz_name: str, tail: str, organizer=None,
            verified: bool = True) -> tuple[str, str]:
    head, title, lines, conflicts = _lines(p, cal_tz_name, organizer, verified)
    plain = [f"{head}{title}", *lines]
    html = [f"{escape(head)}<b>{escape(title)}</b>", *(escape(x) for x in lines)]
    if conflicts:
        plain.append("⚠️ Conflicts with:")
        plain += [f"- {c}" for c in conflicts]
        html.append("⚠️ Conflicts with:<ul>" + "".join(f"<li>{escape(c)}</li>" for c in conflicts)
                    + "</ul>")
    if tail:
        plain.append(tail)
        html.append(escape(tail))
    return "\n".join(plain), "<br>".join(html).replace("</ul><br>", "</ul>")


def render_card(proposal: Proposal, cal_tz_name: str, organizer=None, verified: bool = True
                ) -> tuple[str, str]:
    """organizer (models.Attendee) / verified: shown on invitation lines (service.organizer,
    service.organizer_verified)."""
    return _render(proposal, cal_tz_name, FOOTER if proposal.action == "create" else FOOTER_CONFIRM,
                   organizer, verified)


def render_card_final(proposal: Proposal, status_line: str, cal_tz_name: str = "UTC",
                      organizer=None, verified: bool = True) -> tuple[str, str]:
    """Card text after confirm/cancel/expiry/error: no footer, status line at the end."""
    return _render(proposal, cal_tz_name, status_line, organizer, verified)


MAX_DONE_TITLE = 100
MAX_DONE_ERROR = 200


def _cap(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text[:limit].rstrip() + "…" if len(text) > limit else text


def render_done(proposal: Proposal, cal_tz_name: str, ok: bool = True, error: str = ""
                ) -> tuple[str, str]:
    """One short follow-up line after a confirmed proposal was applied (ok) or failed.
    Never includes description or attendee text."""
    p, b = proposal, proposal.before
    if p.action in ("update", "delete") and b is not None:
        title = b.summary
    else:
        title = p.event.title
    title = _cap(title, MAX_DONE_TITLE)
    if not ok:
        verb = p.action if p.action in ("update", "delete") else "add"
        err = _cap(error, MAX_DONE_ERROR)
        plain = f"⚠️ Couldn't {verb} \"{title}\": {err}"
        return plain, escape(plain)
    if p.action == "update":
        plain = f'✅ Updated "{title}"'
        if p.changes is not None and p.changes.start is not None:
            plain += f" — {_when(p, cal_tz_name)}"
    elif p.action == "delete":
        recurring = bool(p.target and p.target.recurring) or bool(b and b.recurring)
        if recurring and p.scope == "occurrence":
            plain = f'🗑 Deleted this occurrence of "{title}"'
        else:
            plain = f'🗑 Deleted "{title}"'
    else:
        plain = f'✅ Added "{title}" — {_when(p, cal_tz_name)} → {p.calendar.name}'
    return plain, escape(plain)
