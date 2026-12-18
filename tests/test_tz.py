from datetime import date, datetime, timedelta

import pytest

from calendarbot import tz


def test_get_tz_valid_and_invalid():
    assert tz.get_tz("America/Denver") is not None
    assert tz.get_tz("america/denver") is not None
    assert tz.get_tz("UTC") is tz.UTC
    for bad in (None, "", "  ", "Not/AZone", "XYZ+5", "/etc/passwd"):
        assert tz.get_tz(bad) is None


def test_offsets_dst():
    den = tz.get_tz("America/Denver")
    assert datetime(2026, 1, 15, 12, tzinfo=den).utcoffset() == timedelta(hours=-7)
    assert datetime(2026, 7, 15, 12, tzinfo=den).utcoffset() == timedelta(hours=-6)


def test_resolve_default_tz():
    assert tz.resolve_default_tz("Asia/Tokyo", "America/Denver")[0] == "Asia/Tokyo"
    assert tz.resolve_default_tz("", "America/Denver")[0] == "America/Denver"
    assert tz.resolve_default_tz("bogus", None)[0] == "UTC"


def test_parse_when():
    den = tz.get_tz("America/Denver")
    assert tz.parse_when("2026-12-22", den) == date(2026, 12, 22)
    d = tz.parse_when("2026-12-22T15:00", den)
    assert (d.hour, d.tzinfo) == (15, den)
    d = tz.parse_when("2026-12-22T22:00:00Z", den)
    assert d.hour == 15 and d.utcoffset() == timedelta(hours=-7)
    with pytest.raises(ValueError):
        tz.parse_when("next tuesday", den)


def test_date_table():
    t = tz.date_table(datetime(2026, 12, 17, 16, 0), 3)
    assert t == "Thu 2026-12-17; Fri 2026-12-18; Sat 2026-12-19"


def test_canonical_name():
    assert tz.canonical_name("asia/tokyo") == "Asia/Tokyo"
    assert tz.canonical_name("America/Denver") == "America/Denver"
    assert tz.canonical_name("america/los_angeles") == "America/Los_Angeles"
    assert tz.canonical_name("utc") == "UTC"
    for bad in (None, "", "Not/AZone", "../etc/passwd", "America/../Denver", "/etc/passwd",
                "Asia/Tok yo", "Asia/Tokyo;x"):
        assert tz.canonical_name(bad) is None, bad
