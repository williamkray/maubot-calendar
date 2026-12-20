from datetime import date, datetime, time, timedelta, timezone

import pytest

from calendarbot import tz
from calendarbot.agenda import day_window, is_due, parse_time, render_agenda
from calendarbot.models import EventInstance

DEN = tz.get_tz("America/Denver")
UTC = timezone.utc


def _timed(summary, start, end, calendar="Work", **kw):
    return EventInstance(uid=summary, summary=summary, start=start, end=end,
                         calendar=calendar, **kw)


def _allday(summary, start, end, calendar="Work", **kw):
    return EventInstance(uid=summary, summary=summary, start=start, end=end,
                         all_day=True, calendar=calendar, **kw)


# parse_time

def test_parse_time_valid():
    assert parse_time("07:30") == time(7, 30)
    assert parse_time("7:30") == time(7, 30)
    assert parse_time(" 23:59 ") == time(23, 59)
    assert parse_time("00:00") == time(0, 0)


@pytest.mark.parametrize("bad", ["", "noon", "7:3", "24:00", "12:60", "7-30", "07:30:00", "-1:00"])
def test_parse_time_invalid(bad):
    with pytest.raises(ValueError):
        parse_time(bad)


# is_due

AT = time(7, 30)
DAY = date(2026, 12, 17)


def _now(h, m, s=0, day=DAY):
    return datetime(day.year, day.month, day.day, h, m, s, tzinfo=DEN)


def test_is_due_before_at():
    assert is_due(_now(7, 29, 59), AT, None) is False


def test_is_due_at_exactly():
    assert is_due(_now(7, 30), AT, None) is True


def test_is_due_inside_grace():
    assert is_due(_now(7, 45), AT, None) is True
    assert is_due(_now(7, 59, 59), AT, None) is True


def test_is_due_after_grace():
    assert is_due(_now(8, 0), AT, None) is False
    assert is_due(_now(9, 15), AT, None) is False


def test_is_due_custom_grace():
    assert is_due(_now(7, 39), AT, None, grace_minutes=10) is True
    assert is_due(_now(7, 40), AT, None, grace_minutes=10) is False


def test_is_due_already_posted_today():
    assert is_due(_now(7, 35), AT, DAY) is False


def test_is_due_posted_yesterday():
    assert is_due(_now(7, 35), AT, DAY - timedelta(days=1)) is True


# day_window

def _hours(start, end):
    return (end.astimezone(UTC) - start.astimezone(UTC)).total_seconds() / 3600


def test_day_window_denver_spring_forward_is_23h():
    start, end = day_window(date(2026, 3, 8), DEN)
    assert start == datetime(2026, 3, 8, tzinfo=DEN)
    assert end == datetime(2026, 3, 9, tzinfo=DEN)
    assert _hours(start, end) == 23


def test_day_window_denver_fall_back_is_25h():
    start, end = day_window(date(2026, 11, 1), DEN)
    assert start.tzinfo is DEN and end.tzinfo is DEN
    assert _hours(start, end) == 25


def test_day_window_normal_day_is_24h():
    start, end = day_window(date(2026, 12, 17), DEN)
    assert _hours(start, end) == 24
    assert start.utcoffset() == timedelta(hours=-7)


def test_day_window_utc():
    start, end = day_window(date(2026, 12, 31), UTC)
    assert start == datetime(2026, 12, 31, tzinfo=UTC)
    assert end == datetime(2027, 1, 1, tzinfo=UTC)


# render_agenda

def test_render_empty_include_empty():
    plain, html_out = render_agenda(DAY, [], DEN, include_empty=True)
    assert "Agenda for Thu 2026-12-17" in plain
    assert "Nothing scheduled." in plain
    assert "Nothing scheduled." in html_out


def test_render_empty_exclude_empty():
    assert render_agenda(DAY, [], DEN, include_empty=False) is None


def test_render_all_day_before_timed_and_sorted():
    events = [
        _timed("Late", datetime(2026, 12, 17, 16, 0, tzinfo=DEN),
               datetime(2026, 12, 17, 17, 0, tzinfo=DEN)),
        _timed("Early", datetime(2026, 12, 17, 9, 0, tzinfo=DEN),
               datetime(2026, 12, 17, 9, 30, tzinfo=DEN)),
        _allday("Holiday", date(2026, 12, 17), date(2026, 12, 18)),
    ]
    plain, _ = render_agenda(DAY, events, DEN)
    lines = plain.split("\n")
    assert lines[0] == "📅 Agenda for Thu 2026-12-17"
    assert lines[1] == "all day Holiday"
    assert lines[2] == "09:00–09:30 Early"
    assert lines[3] == "16:00–17:00 Late"


def test_render_timed_in_tz_not_utc():
    # 15:00 UTC is 08:00 in Denver (MST, UTC-7)
    ev = _timed("Call", datetime(2026, 12, 17, 15, 0, tzinfo=UTC),
                datetime(2026, 12, 17, 15, 30, tzinfo=UTC))
    plain, _ = render_agenda(DAY, [ev], DEN)
    assert "08:00–08:30 Call" in plain


def test_render_multiple_calendars_adds_names():
    events = [
        _timed("A", datetime(2026, 12, 17, 9, 0, tzinfo=DEN),
               datetime(2026, 12, 17, 10, 0, tzinfo=DEN), calendar="Work"),
        _timed("B", datetime(2026, 12, 17, 11, 0, tzinfo=DEN),
               datetime(2026, 12, 17, 12, 0, tzinfo=DEN), calendar="Home"),
    ]
    plain, _ = render_agenda(DAY, events, DEN)
    assert "09:00–10:00 A (Work)" in plain
    assert "11:00–12:00 B (Home)" in plain


def test_render_single_calendar_no_name():
    events = [
        _timed("A", datetime(2026, 12, 17, 9, 0, tzinfo=DEN),
               datetime(2026, 12, 17, 10, 0, tzinfo=DEN), calendar="Work"),
        _timed("B", datetime(2026, 12, 17, 11, 0, tzinfo=DEN),
               datetime(2026, 12, 17, 12, 0, tzinfo=DEN), calendar="Work"),
    ]
    plain, _ = render_agenda(DAY, events, DEN)
    assert "(Work)" not in plain


def test_render_recurring_and_location():
    ev = _timed("Standup", datetime(2026, 12, 17, 9, 0, tzinfo=DEN),
                datetime(2026, 12, 17, 9, 15, tzinfo=DEN), recurring=True,
                location="Room 4")
    plain, _ = render_agenda(DAY, [ev], DEN)
    assert "09:00–09:15 🔁 Standup — Room 4" in plain


def test_render_escapes_script_in_html_not_plain():
    ev = _timed("<script>alert(1)</script>", datetime(2026, 12, 17, 9, 0, tzinfo=DEN),
                datetime(2026, 12, 17, 10, 0, tzinfo=DEN), location="A & B <b>")
    plain, html_out = render_agenda(DAY, [ev], DEN)
    assert "<script>alert(1)</script>" in plain
    assert "<script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
    assert "A &amp; B &lt;b&gt;" in html_out


def test_render_event_crossing_midnight_shows_date():
    ev = _timed("Party", datetime(2026, 12, 17, 23, 0, tzinfo=DEN),
                datetime(2026, 12, 18, 1, 0, tzinfo=DEN))
    plain, _ = render_agenda(DAY, [ev], DEN)
    assert "23:00–2026-12-18 01:00 Party" in plain


def test_render_event_started_previous_day_shows_start_date():
    ev = _timed("Overnight", datetime(2026, 12, 16, 22, 0, tzinfo=DEN),
                datetime(2026, 12, 17, 2, 0, tzinfo=DEN))
    plain, _ = render_agenda(DAY, [ev], DEN)
    assert "2026-12-16 22:00–02:00 Overnight" in plain


def test_render_multi_day_all_day_shows_range():
    ev = _allday("Conference", date(2026, 12, 16), date(2026, 12, 19))
    plain, _ = render_agenda(DAY, [ev], DEN)
    assert "all day 2026-12-16–2026-12-18 Conference" in plain


# parse_schedules / label

from calendarbot.agenda import MAX_SCHEDULES, Schedule, parse_schedules  # noqa: E402


def test_parse_schedules_valid_and_overrides():
    out, warn = parse_schedules({"schedules": [
        {"time": "07:00", "day": "Today"},
        {"time": "20:00", "day": "TOMORROW", "rooms": ["!a:x"], "include_empty": False},
        {"time": "21:00"},
    ]})
    assert warn == []
    assert out == [Schedule(time(7, 0), "today"),
                   Schedule(time(20, 0), "tomorrow", ["!a:x"], False),
                   Schedule(time(21, 0), "today")]


def test_parse_schedules_legacy_time():
    for cfg in ({"time": "07:45"}, {"time": "07:45", "schedules": None},
                {"time": "07:45", "schedules": []}):
        assert parse_schedules(cfg) == ([Schedule(time(7, 45), "today")], [])
    assert parse_schedules({}) == ([Schedule(time(7, 30), "today")], [])


def test_parse_schedules_wins_over_time():
    out, _ = parse_schedules({"time": "07:45", "schedules": [{"time": "20:00", "day": "tomorrow"}]})
    assert out == [Schedule(time(20, 0), "tomorrow")]


def test_parse_schedules_invalid_entries_skipped():
    out, warn = parse_schedules({"schedules": [
        "nope", {"time": "25:00"}, {"day": "today"}, {"time": "07:00", "day": "yesterday"},
        {"time": "07:00", "rooms": "!a:x"}, {"time": "08:00"}]})
    assert out == [Schedule(time(8, 0), "today")]
    assert len(warn) == 5
    out, warn = parse_schedules({"schedules": "07:00"})
    assert out == [] and len(warn) == 1


def test_parse_schedules_dedupe_and_cap():
    out, warn = parse_schedules({"schedules": [{"time": "7:00"}, {"time": "07:00", "day": "today"},
                                               {"time": "07:00", "day": "tomorrow"}]})
    assert len(out) == 2 and warn == []
    many = [{"time": f"{h:02d}:00"} for h in range(MAX_SCHEDULES + 3)]
    out, warn = parse_schedules({"schedules": many})
    assert len(out) == MAX_SCHEDULES and len(warn) == 1


def test_render_agenda_label():
    plain, h = render_agenda(date(2026, 12, 19), [], DEN, label="tomorrow")
    assert plain.startswith("📅 Agenda for tomorrow, Sat 2026-12-19\n")
    assert "tomorrow" in h
    assert render_agenda(date(2026, 12, 19), [], DEN)[0].startswith("📅 Agenda for Sat 2026-12-19")


def test_parse_schedules_legacy_default_time():
    from calendarbot.agenda import parse_schedules
    s, w = parse_schedules({"enabled": True})
    assert [(x.time.strftime("%H:%M"), x.day) for x in s] == [("07:30", "today")] and not w
    s, w = parse_schedules({"enabled": True, "schedules": []})
    assert s == []
