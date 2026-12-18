"""Shared data types. This is the contract between modules; change only deliberately."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional, Union

DateOrDateTime = Union[date, datetime]


@dataclass
class Calendar:
    url: str                    # absolute URL of the calendar collection, ends with "/"
    name: str                   # displayname (falls back to last path segment)
    tz: Optional[str] = None    # IANA name parsed from CALDAV:calendar-timezone, if any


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


@dataclass
class Proposal:
    event: NewEvent
    calendar: Calendar
    conflicts: list[EventInstance] = field(default_factory=list)
    requester: str = ""         # mxid of the user whose message produced it
    uid: str = ""               # iCalendar UID, generated once per proposal (idempotent retries)
