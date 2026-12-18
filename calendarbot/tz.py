"""Timezone helpers. Uses dateutil.tz ONLY (stdlib zoneinfo is broken in the upstream
maubot image: no tzdata). See SPEC.md §2, §3.6."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, tzinfo
from typing import Optional, Union

from dateutil import tz as _dtz
from dateutil.parser import isoparse

UTC = _dtz.UTC


def _normalize(name: str) -> str:
    # "america/los_angeles" -> "America/Los_Angeles"; keeps "UTC"-style all-caps parts
    return "/".join(
        "_".join(s[:1].upper() + s[1:] for s in part.split("_"))
        for part in name.split("/")
    )


def get_tz(name: Optional[str]) -> Optional[tzinfo]:
    """IANA name -> tzinfo via dateutil.tz.gettz, or None if unknown/empty.
    Never returns local time for ""/None (gettz("") does). Tolerates case differences."""
    if not name or not name.strip():
        return None
    name = name.strip()
    if name.upper() in ("UTC", "Z", "GMT", "ETC/UTC"):
        return UTC
    # gettz also accepts POSIX TZ strings and file paths; restrict to IANA-looking names.
    if name.startswith(("/", ".")):
        return None
    for candidate in (name, _normalize(name)):
        zone = _dtz.gettz(candidate)
        if zone is not None and not isinstance(zone, _dtz.tzlocal):
            # gettz returns a tzstr for things like "EST5EDT"; only accept real zone files
            if isinstance(zone, _dtz.tzstr):
                continue
            return zone
    return None


_TZ_NAME_RE = re.compile(r"[A-Za-z0-9_+\-/]+")


def canonical_name(name: Optional[str]) -> Optional[str]:
    """Canonical IANA spelling ("asia/tokyo" -> "Asia/Tokyo"), or None if unknown/unsafe."""
    if not name or not isinstance(name, str):
        return None
    name = name.strip()
    if not name or ".." in name or not _TZ_NAME_RE.fullmatch(name):
        return None
    if name.upper() in ("UTC", "Z", "GMT", "ETC/UTC"):
        return "UTC"
    if name.startswith("/"):
        return None
    for candidate in (name, _normalize(name)):
        zone = _dtz.gettz(candidate)
        if zone is None or isinstance(zone, (_dtz.tzlocal, _dtz.tzstr)):
            continue
        return candidate
    return None


def resolve_default_tz(config_tz: Optional[str], calendar_tz: Optional[str]) -> tuple[str, tzinfo]:
    """Order: config override -> calendar's tz -> ("UTC", UTC). Skips invalid names."""
    for name in (config_tz, calendar_tz):
        zone = get_tz(name)
        if zone is not None:
            return name.strip(), zone
    return "UTC", UTC


def parse_when(value: str, tz: tzinfo) -> Union[date, datetime]:
    """Parse an ISO 8601 string from the LLM.
    "2026-12-22" -> date; "2026-12-22T15:00[:00]" -> aware datetime in `tz`;
    if the string carries an offset/Z, convert it to `tz`. Raise ValueError on garbage."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"empty date/time: {value!r}")
    value = value.strip()
    try:
        parsed = isoparse(value)
    except (ValueError, OverflowError) as e:
        raise ValueError(f"not an ISO 8601 date/time: {value!r}") from e
    if "T" not in value.upper() and " " not in value:
        return parsed.date()
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def date_table(now: datetime, days: int = 14) -> str:
    """"Thu 2026-12-17; Fri 2026-12-18; ..." starting at now.date(), `days` entries."""
    start = now.date()
    return "; ".join((start + timedelta(days=i)).strftime("%a %Y-%m-%d") for i in range(days))
