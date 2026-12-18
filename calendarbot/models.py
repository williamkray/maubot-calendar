"""Shared data types. This is the contract between modules; change only deliberately."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional, Union

DateOrDateTime = Union[date, datetime]


@dataclass
class Calendar:
    url: str                    # absolute URL of the calendar collection, ends with "/"
    name: str                   # displayname (falls back to last path segment)
    tz: Optional[str] = None    # IANA name parsed from CALDAV:calendar-timezone, if any


@dataclass
class Attendee:
    """An invitee or the organizer (v0.3). `email` is lowercase, no "mailto:" prefix."""
    email: str
    name: str = ""


@dataclass
class EventInstance:
    """One occurrence of an event as read from the server (recurrences expanded)."""
    uid: str
    summary: str
    start: DateOrDateTime       # aware datetime, or date if all_day
    end: DateOrDateTime         # aware datetime, or date (exclusive) if all_day
    all_day: bool = False
    location: str = ""
    description: str = ""
    recurring: bool = False
    href: Optional[str] = None
    calendar: str = ""          # Calendar.name
    calendar_url: str = ""      # Calendar.url (identifies the calendar; names can repeat)
    rrule: str = ""             # master's RRULE value (no "RRULE:" prefix) for recurring events
    # The occurrence slot this instance fills: the RECURRENCE-ID value for an override instance,
    # else its own start. Used as EventRef.occurrence and for the event id.
    recurrence_id: Optional[DateOrDateTime] = None
    override: bool = False      # True for an individually changed (RECURRENCE-ID) instance
    attendees: list[str] = field(default_factory=list)  # ATTENDEE emails (v0.3)
    # v0.3.1: the VEVENT's own VALARMs. `reminders`: minutes before start (sorted, deduped) for
    # relative triggers at/before the start; `other_alarms`: how many we can't express that way.
    reminders: list[int] = field(default_factory=list)
    other_alarms: int = 0


@dataclass
class NewEvent:
    """An event to be written. Timed events: aware datetimes whose tzinfo comes from
    tz.get_tz(tzid). All-day: dates, end exclusive."""
    title: str
    start: DateOrDateTime
    end: DateOrDateTime
    all_day: bool = False
    tzid: Optional[str] = None  # IANA name for timed events; None for all-day
    location: str = ""
    description: str = ""
    created_by: str = ""        # mxid of the confirming user (X-MAUBOT-CREATED-BY)
    rrule: Optional[str] = None # RRULE value without the "RRULE:" prefix (v0.2)
    reminders: list[int] = field(default_factory=list)  # minutes before start -> VALARM DISPLAY (v0.2)
    attendees: list[Attendee] = field(default_factory=list)  # v0.3
    organizer: Optional[Attendee] = None  # v0.3: written as ORGANIZER when attendees are present


@dataclass
class EventRef:
    """Points at an existing event on the server (v0.2)."""
    calendar: str                               # Calendar.name
    href: str                                   # absolute URL of the .ics resource
    uid: str
    occurrence: Optional[DateOrDateTime] = None # start of the specific instance, for recurring events
    recurring: bool = False


@dataclass
class EventChanges:
    """Edits to an existing event (v0.2). None = leave unchanged. For location/description,
    "" means clear. Timed start/end are aware datetimes in tz.get_tz(tzid); all-day are dates
    (end exclusive). If start changes and end is None, the original duration is preserved."""
    title: Optional[str] = None
    start: Optional[DateOrDateTime] = None
    end: Optional[DateOrDateTime] = None
    all_day: Optional[bool] = None
    tzid: Optional[str] = None
    location: Optional[str] = None
    description: Optional[str] = None
    # Recurring series only (instead of start/end): wall-clock delta applied to the master's
    # DTSTART (time of day only; the master's date never changes) and the new event length.
    shift: Optional[timedelta] = None
    duration: Optional[timedelta] = None
    add_attendees: Optional[list[Attendee]] = None      # v0.3
    remove_attendees: Optional[list[str]] = None        # v0.3: emails
    # v0.3.1: None = unchanged; a list REPLACES all VALARMs (minutes before start); [] removes all.
    reminders: Optional[list[int]] = None

    def is_empty(self) -> bool:
        return all(v is None for v in (self.title, self.start, self.end, self.all_day, self.tzid,
                                       self.location, self.description, self.shift, self.duration)) \
            and not self.add_attendees and not self.remove_attendees \
            and self.reminders is None


@dataclass
class Proposal:
    event: NewEvent
    calendar: Calendar
    conflicts: list[EventInstance] = field(default_factory=list)
    requester: str = ""         # mxid of the user whose message produced it
    uid: str = ""               # iCalendar UID, generated once per proposal (idempotent retries)
    # v0.2: edits and deletes. For action != "create", `event` holds the event AS IT WILL BE
    # after the change (for update) or as it is now (for delete), so cards can render it.
    action: str = "create"      # "create" | "update" | "delete"
    target: Optional[EventRef] = None
    before: Optional[EventInstance] = None      # snapshot shown on the card (update/delete)
    changes: Optional[EventChanges] = None      # update only
    scope: str = "series"       # recurring targets: "series" | "occurrence" (occurrence: delete only)
    etag: Optional[str] = None  # ETag of the resource when proposed; writes use If-Match
    has_attendees: bool = False # update/delete of a meeting: the server may notify attendees
    existing_attendees: list[str] = field(default_factory=list)  # emails already on the event
    ics_hash: Optional[str] = None  # sha256 of the resource body at proposal time (weak/no ETag)
