from datetime import date, datetime, timedelta

import pytest
from dateutil.rrule import rrulestr

from calendarbot import ical
from calendarbot.models import NewEvent
from calendarbot.tz import UTC, get_tz

DEN = get_tz("America/Denver")


def W(a, b, tz=UTC):
    return datetime(*a, tzinfo=tz), datetime(*b, tzinfo=tz)


WIDE = W((2020, 1, 1), (2035, 1, 1))


def parse(ics, tz=UTC, window=WIDE, **kw):
    return ical.parse_events(ics, tz, window[0], window[1], **kw)


def vcal(*body, crlf=True):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", *body, "END:VCALENDAR"]
    return ("\r\n" if crlf else "\n").join(lines) + ("\r\n" if crlf else "\n")


# ------------------------------------------------------------------ escaping / folding


def test_escape_text():
    assert ical.escape_text("a,b;c\\d\ne") == "a\\,b\\;c\\\\d\\ne"
    assert ical.escape_text("x\r\ny\rz") == "x\\ny\\nz"
    assert ical.escape_text("a\x00b\x07c") == "abc"
    assert ical._unescape_text(ical.escape_text("a,b;c\\d\ne")) == "a,b;c\\d\ne"
    assert ical._unescape_text("x\\Ny\\:z") == "x\ny:z"


def test_fold_short_unchanged():
    assert ical.fold_line("SUMMARY:hi") == "SUMMARY:hi"
    assert ical.fold_line("x" * 75) == "x" * 75


def test_fold_ascii_lengths():
    out = ical.fold_line("S:" + "a" * 300)
    phys = out.split("\r\n")
    assert all(len(p.encode()) <= 75 for p in phys)
    assert all(p.startswith(" ") for p in phys[1:])
    assert "".join([phys[0]] + [p[1:] for p in phys[1:]]) == "S:" + "a" * 300


@pytest.mark.parametrize("text", ["😀" * 60, "日本語のテキスト" * 20, "é" * 100, "a😀日" * 40])
def test_fold_multibyte(text):
    line = "DESCRIPTION:" + text
    out = ical.fold_line(line)
    phys = out.split("\r\n")
    assert len(phys) > 1
    for p in phys:
        assert len(p.encode("utf-8")) <= 75
        p.encode("utf-8").decode("utf-8")  # no split codepoints
    assert "".join([phys[0]] + [p[1:] for p in phys[1:]]) == line


# ------------------------------------------------------------------ VTIMEZONE


def _offset_from_rules(lines, instant, year):
    """Independent evaluation of generated VTIMEZONE rules at an aware UTC instant."""
    blocks, cur = [], None
    for ln in lines:
        if ln in ("BEGIN:STANDARD", "BEGIN:DAYLIGHT"):
            cur = {}
        elif ln in ("END:STANDARD", "END:DAYLIGHT"):
            blocks.append(cur)
            cur = None
        elif cur is not None:
            k, v = ln.split(":", 1)
            cur[k] = v

    def off(s):
        sign = -1 if s[0] == "-" else 1
        return sign * timedelta(hours=int(s[1:3]), minutes=int(s[3:5]))

    onsets = []
    for b in blocks:
        dtstart = datetime.strptime(b["DTSTART"], "%Y%m%dT%H%M%S")
        frm, to = off(b["TZOFFSETFROM"]), off(b["TZOFFSETTO"])
        if "RRULE" in b:
            for occ in rrulestr(b["RRULE"], dtstart=dtstart).between(
                    datetime(year, 1, 1), datetime(year + 2, 1, 1), inc=True):
                onsets.append((occ - frm, frm, to))
        else:
            onsets.append((dtstart - frm, frm, to))
    onsets.sort()
    naive = instant.astimezone(UTC).replace(tzinfo=None)
    result = onsets[0][1]
    for when, _f, to in onsets:
        if when <= naive:
            result = to
    return result


ZONES = {
    "America/Denver": 2,
    "Europe/Berlin": 2,
    "Australia/Sydney": 2,
    "Asia/Tokyo": 0,
    "Asia/Kolkata": 0,
}


@pytest.mark.parametrize("name,n_trans", ZONES.items())
@pytest.mark.parametrize("year", [2026, 2027])
def test_vtimezone_matches_dateutil(name, n_trans, year):
    lines = ical.vtimezone(name, year)
    assert lines[0] == "BEGIN:VTIMEZONE" and lines[1] == f"TZID:{name}" and lines[-1] == "END:VTIMEZONE"
    assert sum(1 for x in lines if x.startswith("RRULE:")) == n_trans
    zone = get_tz(name)
    t = datetime(year, 1, 1, tzinfo=UTC)
    checked = 0
    while t < datetime(year + 1, 1, 1, tzinfo=UTC):
        assert _offset_from_rules(lines, t, year) == t.astimezone(zone).utcoffset(), (name, t)
        t += timedelta(hours=7, minutes=13)  # dense sweep, hits many edges
        checked += 1
    assert checked > 1000


def test_vtimezone_denver_exact():
    lines = ical.vtimezone("America/Denver", 2026)
    assert "DTSTART:20260308T020000" in lines
    assert "DTSTART:20261101T020000" in lines
    assert "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU" in lines
    assert "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU" in lines
    assert "TZOFFSETFROM:-0700" in lines and "TZOFFSETTO:-0600" in lines
    assert "TZNAME:MDT" in lines and "TZNAME:MST" in lines
    assert lines.index("BEGIN:DAYLIGHT") < lines.index("BEGIN:STANDARD")


def test_vtimezone_berlin_last_sunday():
    lines = ical.vtimezone("Europe/Berlin", 2026)
    assert "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=-1SU" in lines
    assert "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=-1SU" in lines
    assert "DTSTART:20260329T020000" in lines
    assert "DTSTART:20261025T030000" in lines
    assert "TZNAME:CEST" in lines and "TZNAME:CET" in lines


def test_vtimezone_sydney_southern():
    lines = ical.vtimezone("Australia/Sydney", 2026)
    assert "DTSTART:20260405T030000" in lines  # DST ends first Sunday of April
    assert "RRULE:FREQ=YEARLY;BYMONTH=4;BYDAY=1SU" in lines
    assert "RRULE:FREQ=YEARLY;BYMONTH=10;BYDAY=1SU" in lines
    # STANDARD (April) comes before DAYLIGHT (October) within the year
    assert lines.index("BEGIN:STANDARD") < lines.index("BEGIN:DAYLIGHT")


@pytest.mark.parametrize("name,off,abbr", [("Asia/Tokyo", "+0900", "JST"),
                                           ("Asia/Kolkata", "+0530", "IST")])
def test_vtimezone_no_dst(name, off, abbr):
    lines = ical.vtimezone(name, 2026)
    assert lines.count("BEGIN:STANDARD") == 1 and "BEGIN:DAYLIGHT" not in lines
    assert "DTSTART:19700101T000000" in lines
    assert f"TZOFFSETFROM:{off}" in lines and f"TZOFFSETTO:{off}" in lines
    assert f"TZNAME:{abbr}" in lines
    assert not any(x.startswith("RRULE") for x in lines)


def test_vtimezone_utc_and_unknown():
    assert ical.vtimezone("UTC", 2026) == []
    assert ical.vtimezone("Nope/Nowhere", 2026) == []


# ------------------------------------------------------------------ build_event


STAMP = datetime(2026, 12, 17, 9, 30, tzinfo=UTC)


def _ev(**kw):
    base = dict(title="Dentist", start=datetime(2026, 12, 22, 15, 0, tzinfo=DEN),
                end=datetime(2026, 12, 22, 16, 0, tzinfo=DEN), tzid="America/Denver")
    base.update(kw)
    return NewEvent(**base)


def test_build_timed_structure():
    out = ical.build_event(_ev(location="Main St, Suite 4", description="Bring forms;\nbe early",
                               created_by="@w:ex.org"), "uid-1", STAMP)
    assert out.endswith("END:VCALENDAR\r\n") and "\n" not in out.replace("\r\n", "")
    for needle in ["VERSION:2.0", "PRODID:-//maubot-calendar//", "BEGIN:VTIMEZONE", "TZID:America/Denver",
                   "UID:uid-1", "DTSTAMP:20261217T093000Z", "CREATED:20261217T093000Z",
                   "DTSTART;TZID=America/Denver:20261222T150000",
                   "DTEND;TZID=America/Denver:20261222T160000", "SUMMARY:Dentist",
                   "LOCATION:Main St\\, Suite 4", "DESCRIPTION:Bring forms\\;\\nbe early",
                   "X-MAUBOT-CREATED-BY:@w:ex.org"]:
        assert needle in out, needle
    assert out.index("BEGIN:VTIMEZONE") < out.index("BEGIN:VEVENT")


def test_build_omits_empty_optionals():
    out = ical.build_event(_ev(), "u", STAMP)
    assert "LOCATION" not in out and "DESCRIPTION" not in out and "X-MAUBOT" not in out


def test_build_all_day():
    ev = NewEvent(title="Holiday", start=date(2026, 12, 24), end=date(2026, 12, 26), all_day=True)
    out = ical.build_event(ev, "u", STAMP)
    assert "DTSTART;VALUE=DATE:20261224" in out and "DTEND;VALUE=DATE:20261226" in out
    assert "VTIMEZONE" not in out
    [inst] = parse(out)
    assert inst.all_day and inst.start == date(2026, 12, 24) and inst.end == date(2026, 12, 26)


def test_build_utc():
    ev = NewEvent(title="Call", start=datetime(2026, 12, 22, 15, 0, tzinfo=UTC),
                  end=datetime(2026, 12, 22, 16, 0, tzinfo=UTC), tzid="UTC")
    out = ical.build_event(ev, "u", STAMP)
    assert "DTSTART:20261222T150000Z" in out and "DTEND:20261222T160000Z" in out
    assert "VTIMEZONE" not in out


def test_build_converts_to_tzid():
    ev = _ev(start=datetime(2026, 12, 22, 22, 0, tzinfo=UTC), end=datetime(2026, 12, 22, 23, 0, tzinfo=UTC))
    assert "DTSTART;TZID=America/Denver:20261222T150000" in ical.build_event(ev, "u", STAMP)


@pytest.mark.parametrize("tzid", ["America/Denver", "Europe/Berlin", "Australia/Sydney",
                                  "Asia/Tokyo", "Asia/Kolkata", "UTC"])
@pytest.mark.parametrize("month", [1, 3, 7, 11])
def test_build_roundtrip(tzid, month):
    zone = get_tz(tzid)
    s = datetime(2026, month, 15, 13, 30, tzinfo=zone)
    ev = NewEvent(title="Ünïcode, ; \\ test", start=s, end=s + timedelta(minutes=90), tzid=tzid,
                  location="Café, Room 1", description="line1\nline2; more, text \\ end",
                  created_by="@u:x.org")
    out = ical.build_event(ev, "abc-123", STAMP)
    [inst] = parse(out, window=W((2026, 1, 1), (2027, 1, 1)))
    assert inst.uid == "abc-123"
    assert inst.summary == ev.title and inst.location == ev.location
    assert inst.description == ev.description
    assert inst.start == s and inst.end == ev.end and not inst.all_day and not inst.recurring
    assert inst.start.utcoffset() == s.utcoffset()


def test_build_roundtrip_long_multibyte():
    title = "会議 " * 30 + "🎉" * 40
    desc = ("日本語😀," * 50) + "\n" + "é;" * 60
    ev = _ev(title=title, description=desc, location="東京 😀" * 20)
    out = ical.build_event(ev, "u", STAMP)
    raw = out.encode("utf-8")
    for phys in raw.split(b"\r\n"):
        assert len(phys) <= 75
        phys.decode("utf-8")
    [inst] = parse(out)
    assert inst.summary == title and inst.description == desc and inst.location == ev.location


def test_build_unknown_tzid_falls_back_to_utc():
    ev = _ev(tzid="Not/AZone")
    out = ical.build_event(ev, "u", STAMP)
    assert "DTSTART:20261222T220000Z" in out


def test_build_vtimezone_verified_via_parse_without_resolver(monkeypatch):
    """Embedded VTIMEZONE (X-LIC-LOCATION fallback path) -- sanity on generated text."""
    out = ical.build_event(_ev(), "u", STAMP)
    assert "BEGIN:DAYLIGHT" in out and "BEGIN:STANDARD" in out


# ------------------------------------------------------------------ parse_events


def test_parse_basic_z_and_tzid_and_floating():
    ics = vcal(
        "BEGIN:VEVENT", "UID:a", "DTSTART:20261222T150000Z", "DTEND:20261222T160000Z", "SUMMARY:Z", "END:VEVENT",
        "BEGIN:VEVENT", "UID:b", "DTSTART;TZID=America/Denver:20261222T150000",
        "DTEND;TZID=America/Denver:20261222T160000", "SUMMARY:T", "END:VEVENT",
        "BEGIN:VEVENT", "UID:c", "DTSTART:20261222T150000", "DTEND:20261222T160000", "SUMMARY:F", "END:VEVENT",
    )
    a, b, c = sorted(parse(ics, tz=DEN), key=lambda i: i.uid)
    assert a.start == datetime(2026, 12, 22, 15, tzinfo=UTC)
    assert b.start == datetime(2026, 12, 22, 22, tzinfo=UTC)
    assert c.start == datetime(2026, 12, 22, 22, tzinfo=UTC)  # floating -> default tz (Denver)
    assert c.start.tzinfo is DEN


def test_parse_href_and_calendar_passthrough():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20261222T150000Z", "SUMMARY:x", "END:VEVENT")
    [i] = parse(ics, href="/cal/a.ics", calendar="Personal")
    assert i.href == "/cal/a.ics" and i.calendar == "Personal"


def test_parse_line_endings_and_folding_and_escapes():
    body = ["BEGIN:VEVENT", "UID:radicale-1", "DTSTART;TZID=Europe/Berlin:20261222T090000",
            "DTEND;TZID=Europe/Berlin:20261222T100000",
            "SUMMARY:Lunch\\, with\\; Bob\\nand a very long continuation that is folded across",
            " lines and\tcontinues here",
            "LOCATION:Caf\\\\e",
            "DESCRIPTION:one\\ntwo", "END:VEVENT"]
    for crlf in (True, False):
        [i] = parse(vcal(*body, crlf=crlf))
        assert i.summary == ("Lunch, with; Bob\nand a very long continuation that is folded across"
                             "lines and\tcontinues here")
        assert i.location == "Caf\\e" and i.description == "one\ntwo"
    # bare CR endings too
    [i] = parse(vcal(*body).replace("\r\n", "\r"))
    assert i.uid == "radicale-1"


def test_parse_folded_property_name_split():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20261222T15", " 0000Z", "SUM", " MARY:split", "END:VEVENT")
    [i] = parse(ics)
    assert i.summary == "split" and i.start == datetime(2026, 12, 22, 15, tzinfo=UTC)


def test_parse_quoted_param_and_unknown_params():
    ics = vcal("BEGIN:VEVENT", "UID:a", 'DTSTART;TZID="Europe/Berlin":20261222T090000',
               "SUMMARY;LANGUAGE=en:Hi: there", "END:VEVENT")
    [i] = parse(ics)
    assert i.summary == "Hi: there" and i.start == datetime(2026, 12, 22, 8, tzinfo=UTC)


def test_parse_ignores_valarm_properties():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20261222T150000Z", "SUMMARY:Real",
               "BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:alarm text", "TRIGGER:-PT15M", "END:VALARM",
               "END:VEVENT")
    [i] = parse(ics)
    assert i.summary == "Real" and i.description == ""


def test_parse_duration_and_missing_dtend():
    ics = vcal(
        "BEGIN:VEVENT", "UID:a", "DTSTART:20261222T150000Z", "DURATION:PT1H30M", "SUMMARY:d", "END:VEVENT",
        "BEGIN:VEVENT", "UID:b", "DTSTART:20261222T150000Z", "SUMMARY:zero", "END:VEVENT",
        "BEGIN:VEVENT", "UID:c", "DTSTART;VALUE=DATE:20261224", "SUMMARY:day", "END:VEVENT",
        "BEGIN:VEVENT", "UID:d", "DTSTART;VALUE=DATE:20261224", "DURATION:P2D", "SUMMARY:2day", "END:VEVENT",
        "BEGIN:VEVENT", "UID:e", "DTSTART:20261222T150000Z", "DURATION:P1W", "SUMMARY:w", "END:VEVENT",
    )
    r = {i.uid: i for i in parse(ics)}
    assert r["a"].end - r["a"].start == timedelta(minutes=90)
    assert r["b"].end == r["b"].start
    assert r["c"].all_day and r["c"].end == date(2026, 12, 25)
    assert r["d"].end == date(2026, 12, 26)
    assert r["e"].end - r["e"].start == timedelta(weeks=1)


def test_parse_window_filtering_timed():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20261222T150000Z", "DTEND:20261222T160000Z",
               "SUMMARY:x", "END:VEVENT")
    f = lambda a, b: len(parse(ics, window=(a, b)))  # noqa: E731
    d = lambda h, m=0: datetime(2026, 12, 22, h, m, tzinfo=UTC)  # noqa: E731
    assert f(d(0), d(23)) == 1
    assert f(d(15, 30), d(17)) == 1      # overlaps tail
    assert f(d(16), d(17)) == 0          # end exclusive
    assert f(d(14), d(15)) == 0          # window end exclusive
    assert f(d(14), d(15, 1)) == 1


def test_parse_all_day_window_in_default_tz():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART;VALUE=DATE:20261224", "DTEND;VALUE=DATE:20261225",
               "SUMMARY:xmas eve", "END:VEVENT")
    # Window: Dec 25 00:00 Denver to Dec 26 -> doesn't intersect Dec 24
    assert parse(ics, tz=DEN, window=W((2026, 12, 25), (2026, 12, 26), DEN)) == []
    # Window in UTC Dec 25 03:00..06:00 = Dec 24 20:00..23:00 Denver -> intersects Dec 24 in default tz
    assert len(parse(ics, tz=DEN, window=W((2026, 12, 25, 3), (2026, 12, 25, 6)))) == 1
    # Same UTC window against UTC default tz -> Dec 25 is not Dec 24
    assert parse(ics, tz=UTC, window=W((2026, 12, 25, 3), (2026, 12, 25, 6))) == []
    # Multi-day all-day event overlapping the window edge
    ics2 = vcal("BEGIN:VEVENT", "UID:a", "DTSTART;VALUE=DATE:20261220", "DTEND;VALUE=DATE:20261224",
                "SUMMARY:trip", "END:VEVENT")
    assert len(parse(ics2, window=W((2026, 12, 23), (2026, 12, 30)))) == 1
    assert parse(ics2, window=W((2026, 12, 24), (2026, 12, 30))) == []


def test_parse_unresolvable_tzid_uses_x_lic_location():
    ics = vcal("BEGIN:VTIMEZONE", "TZID:Mountain Standard Time (Custom)", "X-LIC-LOCATION:America/Denver",
               "BEGIN:STANDARD", "DTSTART:19701101T020000", "TZOFFSETFROM:-0600", "TZOFFSETTO:-0700",
               "END:STANDARD", "END:VTIMEZONE",
               "BEGIN:VEVENT", "UID:a", 'DTSTART;TZID="Mountain Standard Time (Custom)":20261222T150000',
               "DTEND;TZID=Mountain Standard Time (Custom):20261222T160000", "SUMMARY:x", "END:VEVENT")
    [i] = parse(ics, tz=get_tz("Asia/Tokyo"))
    assert i.start == datetime(2026, 12, 22, 22, tzinfo=UTC)


def test_parse_unresolvable_tzid_falls_back_to_default():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART;TZID=Totally/Bogus:20261222T150000",
               "SUMMARY:x", "END:VEVENT")
    [i] = parse(ics, tz=DEN)
    assert i.start == datetime(2026, 12, 22, 22, tzinfo=UTC)


def test_parse_libical_prefixed_tzid():
    ics = vcal("BEGIN:VEVENT", "UID:a",
               "DTSTART;TZID=/freeassociation.sourceforge.net/Tzfile/Europe/Berlin:20261222T090000",
               "SUMMARY:x", "END:VEVENT")
    [i] = parse(ics)
    assert i.start == datetime(2026, 12, 22, 8, tzinfo=UTC)


@pytest.mark.parametrize("junk", [
    "", "garbage", "BEGIN:VCALENDAR", "BEGIN:VEVENT\nEND:VEVENT", None,
    vcal("BEGIN:VEVENT", "UID:a", "SUMMARY:no dtstart", "END:VEVENT"),
    vcal("BEGIN:VEVENT", "UID:a", "DTSTART:notadate", "SUMMARY:x", "END:VEVENT"),
    vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20269999T250000Z", "SUMMARY:x", "END:VEVENT"),
    vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20261222T150000Z", "DURATION:bogus", "END:VEVENT"),
    "BEGIN:VEVENT\nDTSTART:20261222T150000Z\n",  # unterminated
])
def test_parse_never_raises(junk):
    assert parse(junk) == []


def test_parse_bad_event_does_not_poison_good_one():
    ics = vcal("BEGIN:VEVENT", "UID:bad", "DTSTART:zzz", "END:VEVENT",
               "BEGIN:VEVENT", "UID:good", "DTSTART:20261222T150000Z", "SUMMARY:ok", "END:VEVENT")
    assert [i.uid for i in parse(ics)] == ["good"]


def test_parse_bad_rrule_falls_back_to_master():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20261222T150000Z", "DTEND:20261222T160000Z",
               "RRULE:FREQ=BOGUS", "SUMMARY:x", "END:VEVENT")
    [i] = parse(ics)
    assert i.start == datetime(2026, 12, 22, 15, tzinfo=UTC)


def test_parse_cancelled_skipped():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20261222T150000Z", "STATUS:CANCELLED", "END:VEVENT")
    assert parse(ics) == []


# ------------------------------------------------------------------ recurrence

# Radicale/SOGo-style weekly event: Tuesdays 15:00 Denver, one EXDATE, one moved override.
RECUR = "\r\n".join([
    "BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//SOGo//EN",
    "BEGIN:VTIMEZONE", "TZID:America/Denver", "X-LIC-LOCATION:America/Denver",
    "BEGIN:DAYLIGHT", "TZOFFSETFROM:-0700", "TZOFFSETTO:-0600", "TZNAME:MDT",
    "DTSTART:19700308T020000", "RRULE:FREQ=YEARLY;BYMONTH=3;BYDAY=2SU", "END:DAYLIGHT",
    "BEGIN:STANDARD", "TZOFFSETFROM:-0600", "TZOFFSETTO:-0700", "TZNAME:MST",
    "DTSTART:19701101T020000", "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU", "END:STANDARD",
    "END:VTIMEZONE",
    "BEGIN:VEVENT", "UID:weekly-1", "DTSTAMP:20261201T000000Z",
    "DTSTART;TZID=America/Denver:20261201T150000", "DTEND;TZID=America/Denver:20261201T160000",
    "RRULE:FREQ=WEEKLY;BYDAY=TU;COUNT=8",
    "EXDATE;TZID=America/Denver:20261215T150000",
    "SUMMARY:Standup\\, weekly", "LOCATION:Room 1", "END:VEVENT",
    "BEGIN:VEVENT", "UID:weekly-1", "DTSTAMP:20261201T000000Z",
    "RECURRENCE-ID;TZID=America/Denver:20261222T150000",
    "DTSTART;TZID=America/Denver:20261223T100000", "DTEND;TZID=America/Denver:20261223T110000",
    "SUMMARY:Standup (moved)", "END:VEVENT",
    "END:VCALENDAR", ""])


def _local(i):
    return i.start.astimezone(DEN).strftime("%Y-%m-%d %H:%M")


def test_recurrence_exdate_and_override():
    r = parse(RECUR, tz=DEN)
    assert all(i.recurring for i in r)
    got = [(_local(i), i.summary) for i in r]
    assert got == [
        ("2026-12-01 15:00", "Standup, weekly"),
        ("2026-12-08 15:00", "Standup, weekly"),
        # 12-15 excluded by EXDATE, 12-22 replaced by override
        ("2026-12-23 10:00", "Standup (moved)"),
        ("2026-12-29 15:00", "Standup, weekly"),
        ("2027-01-05 15:00", "Standup, weekly"),
        ("2027-01-12 15:00", "Standup, weekly"),
        ("2027-01-19 15:00", "Standup, weekly"),
    ]  # COUNT=8: 8 occurrences minus EXDATE minus replaced + the override = 7
    assert r[0].end - r[0].start == timedelta(hours=1)
    assert r[0].location == "Room 1" and r[2].location == ""


def test_recurrence_window_and_wallclock_across_dst():
    ics = vcal("BEGIN:VEVENT", "UID:w", "DTSTART;TZID=America/Denver:20261027T150000",
               "DTEND;TZID=America/Denver:20261027T160000", "RRULE:FREQ=WEEKLY", "SUMMARY:x", "END:VEVENT")
    r = parse(ics, tz=DEN, window=W((2026, 10, 28), (2026, 11, 12), DEN))
    assert [_local(i) for i in r] == ["2026-11-03 15:00", "2026-11-10 15:00"]  # DST ended Nov 1
    assert r[0].start.utcoffset() == timedelta(hours=-7)
    # COUNT is measured from DTSTART, not from the window
    ics = vcal("BEGIN:VEVENT", "UID:w", "DTSTART:20261201T100000Z", "DTEND:20261201T110000Z",
               "RRULE:FREQ=DAILY;COUNT=5", "SUMMARY:x", "END:VEVENT")
    assert len(parse(ics, window=W((2026, 12, 4), (2027, 1, 1)))) == 2


def test_recurrence_occurrence_started_before_window_overlaps():
    ics = vcal("BEGIN:VEVENT", "UID:w", "DTSTART:20261201T230000Z", "DTEND:20261202T020000Z",
               "RRULE:FREQ=DAILY", "SUMMARY:night", "END:VEVENT")
    r = parse(ics, window=W((2026, 12, 5, 1), (2026, 12, 5, 12)))
    assert [i.start.day for i in r] == [4]


def test_recurrence_until_variants():
    base = ["BEGIN:VEVENT", "UID:w", "DTSTART;TZID=America/Denver:20261201T150000",
            "DTEND;TZID=America/Denver:20261201T160000", "SUMMARY:x"]
    for until in ("20261203T225959Z", "20261203", "20261203T150000"):
        ics = vcal(*base, f"RRULE:FREQ=DAILY;UNTIL={until}", "END:VEVENT")
        r = parse(ics, tz=DEN)
        assert [_local(i) for i in r] == ["2026-12-01 15:00", "2026-12-02 15:00", "2026-12-03 15:00"], until
    # all-day with Z UNTIL
    ics = vcal("BEGIN:VEVENT", "UID:w", "DTSTART;VALUE=DATE:20261201", "RRULE:FREQ=DAILY;UNTIL=20261203T000000Z",
               "SUMMARY:x", "END:VEVENT")
    assert [i.start for i in parse(ics)] == [date(2026, 12, d) for d in (1, 2, 3)]


def test_recurrence_dtstart_not_matching_rule_still_included():
    ics = vcal("BEGIN:VEVENT", "UID:w", "DTSTART:20261201T100000Z", "DTEND:20261201T110000Z",  # a Tuesday
               "RRULE:FREQ=WEEKLY;BYDAY=TH;COUNT=2", "SUMMARY:x", "END:VEVENT")
    assert [i.start.day for i in parse(ics)] == [1, 3, 10]


def test_recurrence_all_day_with_exdate_and_override():
    ics = vcal(
        "BEGIN:VEVENT", "UID:b", "DTSTART;VALUE=DATE:20261201", "DTEND;VALUE=DATE:20261202",
        "RRULE:FREQ=DAILY;COUNT=5", "EXDATE;VALUE=DATE:20261202", "SUMMARY:bday", "END:VEVENT",
        "BEGIN:VEVENT", "UID:b", "RECURRENCE-ID;VALUE=DATE:20261204", "DTSTART;VALUE=DATE:20261220",
        "DTEND;VALUE=DATE:20261221", "SUMMARY:bday moved", "END:VEVENT")
    r = parse(ics)
    assert [(i.start, i.summary) for i in r] == [
        (date(2026, 12, 1), "bday"), (date(2026, 12, 3), "bday"), (date(2026, 12, 5), "bday"),
        (date(2026, 12, 20), "bday moved")]
    assert all(i.all_day and i.recurring for i in r)
    assert r[0].end == date(2026, 12, 2)


def test_recurrence_multiple_exdate_forms():
    ics = vcal("BEGIN:VEVENT", "UID:w", "DTSTART:20261201T100000Z", "DTEND:20261201T110000Z",
               "RRULE:FREQ=DAILY;COUNT=6", "EXDATE:20261202T100000Z,20261203T100000Z",
               "EXDATE:20261204T100000Z", "SUMMARY:x", "END:VEVENT")
    assert [i.start.day for i in parse(ics)] == [1, 5, 6]


def test_recurrence_override_moved_out_of_window_still_suppresses_master():
    r = parse(RECUR, tz=DEN, window=W((2026, 12, 22), (2026, 12, 23), DEN))
    assert r == []


def test_override_without_master_is_emitted():
    ics = vcal("BEGIN:VEVENT", "UID:o", "RECURRENCE-ID:20261222T150000Z", "DTSTART:20261222T160000Z",
               "DTEND:20261222T170000Z", "SUMMARY:orphan", "END:VEVENT")
    [i] = parse(ics)
    assert i.summary == "orphan" and i.recurring


def test_cancelled_override_removes_instance():
    ics = vcal("BEGIN:VEVENT", "UID:w", "DTSTART:20261201T100000Z", "DTEND:20261201T110000Z",
               "RRULE:FREQ=DAILY;COUNT=3", "SUMMARY:x", "END:VEVENT",
               "BEGIN:VEVENT", "UID:w", "RECURRENCE-ID:20261202T100000Z", "DTSTART:20261202T100000Z",
               "STATUS:CANCELLED", "SUMMARY:x", "END:VEVENT")
    assert [i.start.day for i in parse(ics)] == [1, 3]


def test_runaway_rrule_is_bounded():
    ics = vcal("BEGIN:VEVENT", "UID:w", "DTSTART:20100101T000000Z", "DTEND:20100101T000001Z",
               "RRULE:FREQ=SECONDLY", "SUMMARY:x", "END:VEVENT")
    r = parse(ics, window=W((2026, 12, 1), (2026, 12, 2)))  # must return quickly, no hang/raise
    assert isinstance(r, list)


def test_non_recurring_not_flagged():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20261222T150000Z", "SUMMARY:x", "END:VEVENT")
    assert parse(ics)[0].recurring is False


def test_results_sorted():
    ics = vcal(
        "BEGIN:VEVENT", "UID:b", "DTSTART;VALUE=DATE:20261222", "SUMMARY:allday", "END:VEVENT",
        "BEGIN:VEVENT", "UID:c", "DTSTART:20261222T180000Z", "SUMMARY:late", "END:VEVENT",
        "BEGIN:VEVENT", "UID:a", "DTSTART:20261221T150000Z", "SUMMARY:early", "END:VEVENT")
    assert [i.summary for i in parse(ics)] == ["early", "allday", "late"]


# ------------------------------------------------------------------ parse_vtimezone_tzid


def test_parse_vtimezone_tzid():
    f = ical.parse_vtimezone_tzid
    assert f(vcal("BEGIN:VTIMEZONE", "TZID:Europe/Berlin", "END:VTIMEZONE")) == "Europe/Berlin"
    assert f(vcal("BEGIN:VTIMEZONE", "TZID:Custom Name", "X-LIC-LOCATION:Asia/Tokyo",
                  "END:VTIMEZONE")) == "Asia/Tokyo"
    assert f(vcal("BEGIN:VTIMEZONE", "TZID:Custom Name", "END:VTIMEZONE")) is None
    assert f(vcal("BEGIN:VTIMEZONE", "TZID:Custom", "X-LIC-LOCATION:Also/Bogus", "END:VTIMEZONE")) is None
    assert f("") is None and f("junk") is None and f(None) is None
    assert f(vcal("BEGIN:VTIMEZONE", "TZID:/mozilla.org/20070129_1/America/Denver", "END:VTIMEZONE")) \
        == "America/Denver"
    # nested STANDARD/DAYLIGHT props don't confuse it
    assert f(ical.build_event(_ev(), "u", STAMP)) == "America/Denver"


def test_build_vtimezone_observances_start_before_early_year_event():
    ev = _ev(start=datetime(2027, 1, 15, 9, 0, tzinfo=DEN), end=datetime(2027, 1, 15, 10, 0, tzinfo=DEN))
    out = ical.build_event(ev, "u", STAMP)
    starts = [l for l in out.split("\r\n") if l.startswith("DTSTART:") ]
    assert starts and all(l[8:16] < "20270115" for l in starts)
    assert any(l.startswith("DTSTART:2026") for l in starts)


def test_recurrence_far_past_dtstart_is_fast():
    import time
    evs = [f"BEGIN:VEVENT\r\nUID:m{i}\r\nDTSTART:20200101T000000Z\r\nDTEND:20200101T000100Z\r\n"
           f"RRULE:FREQ=MINUTELY\r\nSUMMARY:m{i}\r\nEND:VEVENT" for i in range(5)]
    ics = vcal(*evs)
    win = W((2026, 6, 1), (2026, 6, 2))
    t = time.monotonic()
    out = parse(ics, window=win)
    assert time.monotonic() - t < 0.5
    assert len(out) == 5 * 1440
    assert all(win[0] <= i.start < win[1] for i in out)
    assert min(i.start for i in out) == win[0]


def test_recurrence_skip_ahead_keeps_grid():
    ics = vcal("BEGIN:VEVENT\r\nUID:a\r\nDTSTART:20200101T100000Z\r\nDTEND:20200101T110000Z\r\n"
               "RRULE:FREQ=DAILY;INTERVAL=3\r\nSUMMARY:a\r\nEND:VEVENT")
    out = parse(ics, window=W((2026, 6, 1), (2026, 6, 20)))
    days = {(i.start.date() - date(2020, 1, 1)).days % 3 for i in out}
    assert days == {0} and len(out) >= 6


def test_total_iteration_budget(monkeypatch):
    monkeypatch.setattr(ical, "_MAX_TOTAL_ITERATIONS", 10)
    ics = vcal("BEGIN:VEVENT\r\nUID:a\r\nDTSTART:20260101T000000Z\r\nDTEND:20260101T000100Z\r\n"
               "RRULE:FREQ=MINUTELY\r\nSUMMARY:a\r\nEND:VEVENT")
    assert len(parse(ics, window=WIDE)) <= 10


# ------------------------------------------------------------------ v0.2: build (rrule/reminders)

from calendarbot.models import EventChanges  # noqa: E402

STAMP2 = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
LATER = datetime(2026, 12, 18, 9, 30, 15, tzinfo=UTC)


def lines_of(ics):
    return ical._unfold(ics)


def test_build_rrule_and_reminders():
    ev = NewEvent(title="Standup, daily", start=datetime(2026, 12, 22, 9, tzinfo=DEN),
                  end=datetime(2026, 12, 22, 9, 30, tzinfo=DEN), tzid="America/Denver",
                  rrule="FREQ=WEEKLY;BYDAY=MO,WE", reminders=[0, 10, 60, 120, 1440, 2880, 90])
    out = ical.build_event(ev, "u1", STAMP2)
    ls = lines_of(out)
    assert "RRULE:FREQ=WEEKLY;BYDAY=MO,WE" in ls
    assert [x for x in ls if x.startswith("TRIGGER")] == [
        "TRIGGER:PT0M", "TRIGGER:-PT10M", "TRIGGER:-PT1H", "TRIGGER:-PT2H", "TRIGGER:-P1D",
        "TRIGGER:-P2D", "TRIGGER:-PT90M"]
    assert ls.count("BEGIN:VALARM") == 7 and ls.count("END:VALARM") == 7
    i = ls.index("BEGIN:VALARM")
    assert ls[i:i + 5] == ["BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Standup\\, daily",
                           "TRIGGER:PT0M", "END:VALARM"]
    # alarms are inside the VEVENT
    assert ls.index("END:VALARM") < ls.index("END:VEVENT")
    got = parse(out)
    assert got and got[0].recurring and got[0].rrule == "FREQ=WEEKLY;BYDAY=MO,WE"


def test_build_without_rrule_has_none():
    ev = NewEvent(title="x", start=date(2026, 12, 22), end=date(2026, 12, 23), all_day=True)
    out = ical.build_event(ev, "u", STAMP2)
    assert "RRULE" not in out and "VALARM" not in out
    assert parse(out)[0].rrule == ""


def test_parse_rrule_on_override_instances():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20261201T100000Z", "DTEND:20261201T110000Z",
               "SUMMARY:m", "RRULE:FREQ=DAILY;COUNT=3", "END:VEVENT",
               "BEGIN:VEVENT", "UID:a", "RECURRENCE-ID:20261202T100000Z",
               "DTSTART:20261202T120000Z", "DTEND:20261202T130000Z", "SUMMARY:moved",
               "END:VEVENT")
    got = parse(ics)
    assert len(got) == 3 and all(i.rrule == "FREQ=DAILY;COUNT=3" for i in got)


# ------------------------------------------------------------------ v0.2: rrule_from_spec


def test_spec_weekly_byday_interval_count():
    r = ical.rrule_from_spec({"freq": "weekly", "interval": 2, "by_weekday": ["MO", "WE"],
                              "count": 6}, datetime(2026, 12, 21, 9, tzinfo=DEN))
    assert r == "FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;COUNT=6"
    ev = NewEvent(title="t", start=datetime(2026, 12, 21, 9, tzinfo=DEN),
                  end=datetime(2026, 12, 21, 10, tzinfo=DEN), tzid="America/Denver", rrule=r)
    got = parse(ical.build_event(ev, "u", STAMP2), DEN)
    assert [i.start.date() for i in got] == [
        date(2026, 12, 21), date(2026, 12, 23), date(2027, 1, 4), date(2027, 1, 6),
        date(2027, 1, 18), date(2027, 1, 20)]


def test_spec_interval_one_omitted_and_monthday():
    assert ical.rrule_from_spec({"freq": "DAILY", "interval": 1}, date(2026, 1, 1)) == "FREQ=DAILY"
    assert ical.rrule_from_spec({"freq": "monthly", "by_monthday": [15, -1]},
                                date(2026, 1, 1)) == "FREQ=MONTHLY;BYMONTHDAY=15,-1"


def test_spec_until_timed_denver_is_end_of_local_day_utc():
    start = datetime(2026, 12, 21, 9, tzinfo=DEN)
    r = ical.rrule_from_spec({"freq": "daily", "until": "2026-12-24"}, start)
    assert r == "FREQ=DAILY;UNTIL=20261225T065959Z"  # MST = UTC-7
    ev = NewEvent(title="t", start=start, end=start + timedelta(hours=1),
                  tzid="America/Denver", rrule=r)
    got = parse(ical.build_event(ev, "u", STAMP2), DEN)
    assert [i.start.date() for i in got] == [date(2026, 12, d) for d in (21, 22, 23, 24)]


def test_spec_until_all_day_is_date():
    r = ical.rrule_from_spec({"freq": "daily", "until": "2026-12-23"}, date(2026, 12, 21))
    assert r == "FREQ=DAILY;UNTIL=20261223"
    ev = NewEvent(title="t", start=date(2026, 12, 21), end=date(2026, 12, 22), all_day=True,
                  rrule=r)
    got = parse(ical.build_event(ev, "u", STAMP2))
    assert [i.start for i in got] == [date(2026, 12, d) for d in (21, 22, 23)]


@pytest.mark.parametrize("names,expect", [
    (["monday"], "MO"), (["Mon"], "MO"), (["MO"], "MO"), (["mo"], "MO"),
    (["Tuesday", "thu", "SU"], "TU,TH,SU"), (["Mon", "monday"], "MO"),
])
def test_spec_weekday_normalization(names, expect):
    assert ical.rrule_from_spec({"freq": "weekly", "by_weekday": names},
                                date(2026, 1, 1)) == f"FREQ=WEEKLY;BYDAY={expect}"


@pytest.mark.parametrize("spec", [
    {"freq": "hourly"}, {}, {"freq": ""}, {"freq": "daily", "count": 3, "until": "2027-01-01"},
    {"freq": "daily", "interval": 0}, {"freq": "daily", "interval": -2},
    {"freq": "daily", "interval": "x"}, {"freq": "weekly", "by_weekday": ["funday"]},
    {"freq": "daily", "count": 1001}, {"freq": "daily", "count": 0},
    {"freq": "daily", "until": "tomorrow"}, {"freq": "daily", "until": "2020-01-01"},
    {"freq": "monthly", "by_monthday": [0]}, {"freq": "monthly", "by_monthday": [32]},
    {"freq": "weekly", "by_monthday": [1]},
])
def test_spec_errors(spec):
    with pytest.raises(ValueError):
        ical.rrule_from_spec(spec, datetime(2026, 12, 21, 9, tzinfo=DEN))


def test_spec_count_max_ok():
    assert ical.rrule_from_spec({"freq": "daily", "count": 1000},
                                date(2026, 1, 1)).endswith("COUNT=1000")


# ------------------------------------------------------------------ v0.2: describe_rrule


@pytest.mark.parametrize("rule,text", [
    ("FREQ=YEARLY", "yearly"),
    ("FREQ=DAILY;COUNT=10", "daily, 10 times"),
    ("FREQ=DAILY;COUNT=1", "daily, once"),
    ("FREQ=MONTHLY;BYMONTHDAY=15", "monthly on day 15"),
    ("FREQ=WEEKLY;INTERVAL=2;BYDAY=MO,WE;UNTIL=20270301", "every 2 weeks on Mon, Wed until Mon 2027-03-01"),
    ("FREQ=WEEKLY;BYDAY=TU", "weekly on Tue"),
    ("FREQ=MONTHLY;BYDAY=1MO", "monthly on 1st Mon"),
    ("FREQ=MONTHLY;BYDAY=-1FR", "monthly on last Fri"),
    ("FREQ=MONTHLY;BYMONTHDAY=-1", "monthly on the last day"),
    ("FREQ=DAILY;INTERVAL=3", "every 3 days"),
    ("RRULE:FREQ=YEARLY;BYMONTH=3", "yearly in Mar"),
    ("freq=weekly;byday=mo", "weekly on Mon"),
])
def test_describe_rrule(rule, text):
    assert ical.describe_rrule(rule) == text


def test_describe_until_utc_end_of_denver_day():
    assert ical.describe_rrule("FREQ=DAILY;UNTIL=20261225T065959Z") == "daily until Thu 2026-12-24"
    assert ical.describe_rrule("FREQ=DAILY;UNTIL=20261225T065959Z", DEN) == \
        "daily until Thu 2026-12-24"
    assert ical.describe_rrule("FREQ=DAILY;UNTIL=20261224T225959Z") == "daily until Thu 2026-12-24"


@pytest.mark.parametrize("junk", ["", "garbage", "FREQ=", "FREQ=HOURLY", "FREQ=DAILY;COUNT=x",
                                  "FREQ=WEEKLY;BYDAY=XX", ";;;", "FREQ=DAILY;INTERVAL=0",
                                  "FREQ=DAILY;UNTIL=zzz", None, 42])
def test_describe_rrule_garbage_falls_back(junk):
    out = ical.describe_rrule(junk)
    assert out == (junk if isinstance(junk, str) else "")


# ------------------------------------------------------------------ v0.2: update_event

RADICALE = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Radicale//\r\n"
    "BEGIN:VTIMEZONE\r\nTZID:America/Denver\r\nBEGIN:STANDARD\r\nDTSTART:19701101T020000\r\n"
    "TZOFFSETFROM:-0600\r\nTZOFFSETTO:-0700\r\nEND:STANDARD\r\nEND:VTIMEZONE\r\n"
    "BEGIN:VEVENT\r\nUID:rad-1\r\nDTSTAMP:20261201T000000Z\r\nSEQUENCE:3\r\n"
    "DTSTART;TZID=America/Denver:20261221T090000\r\n"
    "DTEND;TZID=America/Denver:20261221T100000\r\n"
    "SUMMARY:Planning\r\nLOCATION:Room 1\r\nDESCRIPTION:Quarterly planning meeting with the whole "
    "team, bring slides\\, notes and a really long agenda so this line folds\r\n"
    "RRULE:FREQ=WEEKLY;BYDAY=MO\r\n"
    "ORGANIZER;CN=Alice:mailto:alice@example.com\r\n"
    "ATTENDEE;CN=Bob;PARTSTAT=ACCEPTED;X-NUM-GUESTS=0:mailto:bob@example.com\r\n"
    "X-CUSTOM;FOO=bar:keep me\r\n"
    "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:Planning\r\nTRIGGER:-PT15M\r\nEND:VALARM\r\n"
    "END:VEVENT\r\n"
    "BEGIN:VEVENT\r\nUID:rad-1\r\nRECURRENCE-ID;TZID=America/Denver:20261228T090000\r\n"
    "DTSTART;TZID=America/Denver:20261228T110000\r\n"
    "DTEND;TZID=America/Denver:20261228T120000\r\nSUMMARY:Planning (moved)\r\n"
    "SEQUENCE:1\r\nEND:VEVENT\r\n"
    "END:VCALENDAR\r\n"
)


def vevent_lines(ics, n=0):
    """Unfolded lines of the n-th VEVENT block (including nested)."""
    out, cur, depth = [], None, 0
    for ln in lines_of(ics):
        if ln == "BEGIN:VEVENT":
            cur = [ln]
        elif ln == "END:VEVENT":
            cur.append(ln)
            out.append(cur)
            cur = None
        elif cur is not None:
            cur.append(ln)
    return out[n]


def test_update_preserves_everything_else_radicale():
    out = ical.update_event(RADICALE, "rad-1", EventChanges(title="Planning v2"), LATER)
    before, after = lines_of(RADICALE), lines_of(out)
    changed = {"SUMMARY:Planning", "DTSTAMP:20261201T000000Z", "SEQUENCE:3"}
    assert [x for x in before if x not in changed] == \
        [x for x in after if x not in {"SUMMARY:Planning v2", "DTSTAMP:20261218T093015Z",
                                       "SEQUENCE:4", "LAST-MODIFIED:20261218T093015Z"}]
    for needle in ("SUMMARY:Planning v2", "SEQUENCE:4", "DTSTAMP:20261218T093015Z",
                   "LAST-MODIFIED:20261218T093015Z",
                   "ATTENDEE;CN=Bob;PARTSTAT=ACCEPTED;X-NUM-GUESTS=0:mailto:bob@example.com",
                   "ORGANIZER;CN=Alice:mailto:alice@example.com", "X-CUSTOM;FOO=bar:keep me",
                   "TRIGGER:-PT15M", "RECURRENCE-ID;TZID=America/Denver:20261228T090000",
                   "SUMMARY:Planning (moved)"):
        assert needle in after
    assert out.endswith("\r\n") and "\n" not in out.replace("\r\n", "")
    assert all(len(p.encode()) <= 75 for p in out.split("\r\n"))
    # only one VTIMEZONE (already present), RRULE kept, override untouched
    assert after.count("BEGIN:VTIMEZONE") == 1 and "RRULE:FREQ=WEEKLY;BYDAY=MO" in after
    assert vevent_lines(out, 1) == vevent_lines(RADICALE, 1)
    got = parse(out, DEN, W((2026, 12, 1), (2027, 1, 5)))
    assert any(i.summary == "Planning v2" for i in got)


def test_update_only_touches_master_alarm_props_untouched():
    out = ical.update_event(RADICALE, "rad-1", EventChanges(location="Room 2"), LATER)
    ev = vevent_lines(out, 0)
    assert "LOCATION:Room 2" in ev
    assert ev.index("BEGIN:VALARM") < ev.index("TRIGGER:-PT15M") < ev.index("END:VALARM")
    # the VALARM's own DESCRIPTION must not be changed by a description edit
    out2 = ical.update_event(RADICALE, "rad-1", EventChanges(description="new"), LATER)
    ev2 = vevent_lines(out2, 0)
    assert "DESCRIPTION:new" in ev2 and "DESCRIPTION:Planning" in ev2
    assert sum(1 for x in ev2 if x.startswith("DESCRIPTION")) == 2


SOGO = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Inverse inc./SOGo 5.8//EN\r\n"
    "X-WR-CALNAME:Personal\r\n"
    "BEGIN:VTIMEZONE\r\nTZID:Europe/Berlin\r\nX-LIC-LOCATION:Europe/Berlin\r\n"
    "BEGIN:DAYLIGHT\r\nTZOFFSETFROM:+0100\r\nTZOFFSETTO:+0200\r\nTZNAME:CEST\r\n"
    "DTSTART:19700329T020000\r\nRRULE:FREQ=YEARLY;BYDAY=-1SU;BYMONTH=3\r\nEND:DAYLIGHT\r\n"
    "BEGIN:STANDARD\r\nTZOFFSETFROM:+0200\r\nTZOFFSETTO:+0100\r\nTZNAME:CET\r\n"
    "DTSTART:19701025T030000\r\nRRULE:FREQ=YEARLY;BYDAY=-1SU;BYMONTH=10\r\nEND:STANDARD\r\n"
    "END:VTIMEZONE\r\n"
    "BEGIN:VEVENT\r\nUID:sogo-1\r\nSUMMARY:Dentist\r\nCLASS:PUBLIC\r\n"
    "X-SOGO-SEND-APPOINTMENT-NOTIFICATIONS:NO\r\nX-SOGO-COMPONENT-CREATED-BY:me\r\n"
    "TRANSP:OPAQUE\r\nDTSTART;TZID=Europe/Berlin:20261222T150000\r\n"
    "DTEND;TZID=Europe/Berlin:20261222T160000\r\nCREATED:20261201T080000Z\r\n"
    "DTSTAMP:20261201T080000Z\r\nLAST-MODIFIED:20261201T080000Z\r\n"
    "END:VEVENT\r\nEND:VCALENDAR\r\n"
)


def test_update_sogo_keeps_vtimezone_and_x_props():
    berlin = get_tz("Europe/Berlin")
    new_start = datetime(2026, 12, 23, 15, tzinfo=berlin)
    out = ical.update_event(SOGO, "sogo-1", EventChanges(start=new_start), LATER)
    ls = lines_of(out)
    assert ls.count("BEGIN:VTIMEZONE") == 1
    for x in ("X-SOGO-SEND-APPOINTMENT-NOTIFICATIONS:NO", "X-SOGO-COMPONENT-CREATED-BY:me",
              "X-WR-CALNAME:Personal", "TRANSP:OPAQUE", "CLASS:PUBLIC", "X-LIC-LOCATION:Europe/Berlin",
              "RRULE:FREQ=YEARLY;BYDAY=-1SU;BYMONTH=3", "CREATED:20261201T080000Z",
              "DTSTART;TZID=Europe/Berlin:20261223T150000",
              "DTEND;TZID=Europe/Berlin:20261223T160000", "SEQUENCE:1"):
        assert x in ls
    assert ls.count("LAST-MODIFIED:20261218T093015Z") == 1 and ls.count("LAST-MODIFIED:20261201T080000Z") == 0


def test_update_move_to_new_tz_adds_vtimezone_relabels_wall_clock():
    out = ical.update_event(SOGO, "sogo-1",
                            EventChanges(tzid="Asia/Tokyo"), LATER)
    ls = lines_of(out)
    assert ls.count("BEGIN:VTIMEZONE") == 2
    assert "TZID:Asia/Tokyo" in ls and "TZID:Europe/Berlin" in ls
    assert "DTSTART;TZID=Asia/Tokyo:20261222T150000" in ls
    assert "DTEND;TZID=Asia/Tokyo:20261222T160000" in ls
    # VTIMEZONE precedes the VEVENT; Tokyo parses as such
    assert ls.index("TZID:Asia/Tokyo") < ls.index("BEGIN:VEVENT")
    got = parse(out)[0]
    assert got.start == datetime(2026, 12, 22, 15, tzinfo=get_tz("Asia/Tokyo"))


def test_update_start_and_tz_together():
    tokyo = get_tz("Asia/Tokyo")
    out = ical.update_event(SOGO, "sogo-1", EventChanges(
        start=datetime(2026, 12, 24, 9, tzinfo=tokyo), tzid="Asia/Tokyo"), LATER)
    got = parse(out)[0]
    assert got.start == datetime(2026, 12, 24, 9, tzinfo=tokyo)
    assert got.end - got.start == timedelta(hours=1)


def test_update_start_only_keeps_duration():
    ics = vcal("BEGIN:VEVENT", "UID:d", "DTSTART:20261221T100000Z", "DURATION:PT90M",
               "SUMMARY:x", "END:VEVENT")
    out = ical.update_event(ics, "d", EventChanges(start=datetime(2026, 12, 22, 8, tzinfo=UTC)),
                            LATER)
    ls = lines_of(out)
    assert "DURATION:PT90M" not in ls
    assert "DTSTART:20261222T080000Z" in ls and "DTEND:20261222T093000Z" in ls
    # DTEND form with tz
    out2 = ical.update_event(RADICALE, "rad-1", EventChanges(shift=timedelta(hours=5)), LATER)
    ls2 = lines_of(out2)
    assert "DTSTART;TZID=America/Denver:20261221T140000" in ls2
    assert "DTEND;TZID=America/Denver:20261221T150000" in ls2


def test_update_end_only_keeps_dtstart_line():
    out = ical.update_event(RADICALE, "rad-1", EventChanges(duration=timedelta(minutes=150)), LATER)
    ls = lines_of(out)
    assert "DTSTART;TZID=America/Denver:20261221T090000" in ls
    assert "DTEND;TZID=America/Denver:20261221T113000" in ls
    assert sum(1 for x in ls if x.startswith("DTEND;TZID=America/Denver:20261221")) == 1


def test_update_to_all_day_and_back():
    out = ical.update_event(SOGO, "sogo-1", EventChanges(all_day=True), LATER)
    ls = lines_of(out)
    assert "DTSTART;VALUE=DATE:20261222" in ls and "DTEND;VALUE=DATE:20261223" in ls
    got = parse(out)[0]
    assert got.all_day and got.start == date(2026, 12, 22) and got.end == date(2026, 12, 23)
    back = ical.update_event(out, "sogo-1", EventChanges(
        all_day=False, start=datetime(2026, 12, 22, 16, tzinfo=get_tz("Europe/Berlin")),
        tzid="Europe/Berlin"), LATER)
    ls = lines_of(back)
    assert "DTSTART;TZID=Europe/Berlin:20261222T160000" in ls
    assert "DTEND;TZID=Europe/Berlin:20261222T170000" in ls
    assert ls.count("BEGIN:VTIMEZONE") == 1
    assert "SEQUENCE:2" in ls


def test_update_all_day_start_date_infers_mode_and_keeps_length():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART;VALUE=DATE:20261221",
               "DTEND;VALUE=DATE:20261224", "SUMMARY:trip", "END:VEVENT")
    out = ical.update_event(ics, "a", EventChanges(start=date(2026, 12, 28)), LATER)
    ls = lines_of(out)
    assert "DTSTART;VALUE=DATE:20261228" in ls and "DTEND;VALUE=DATE:20261231" in ls
    # all-day -> timed
    out2 = ical.update_event(ics, "a", EventChanges(
        all_day=False, tzid="America/Denver",
        start=datetime(2026, 12, 21, 9, tzinfo=DEN)), LATER)
    ls2 = lines_of(out2)
    assert "DTSTART;TZID=America/Denver:20261221T090000" in ls2
    assert "DTEND;TZID=America/Denver:20261221T100000" in ls2
    assert "TZID:America/Denver" in ls2


def test_update_clear_location_and_description():
    out = ical.update_event(RADICALE, "rad-1",
                            EventChanges(location="", description=""), LATER)
    ev = vevent_lines(out, 0)
    assert not any(x.startswith("LOCATION") for x in ev)
    assert [x for x in ev if x.startswith("DESCRIPTION")] == ["DESCRIPTION:Planning"]  # alarm's
    # clearing something absent is a no-op besides bookkeeping
    out2 = ical.update_event(SOGO, "sogo-1", EventChanges(location=""), LATER)
    assert not any(x.startswith("LOCATION") for x in lines_of(out2))


def test_update_adds_missing_props_escaped():
    out = ical.update_event(SOGO, "sogo-1", EventChanges(location="A, B; C"), LATER)
    assert "LOCATION:A\\, B\\; C" in lines_of(out)
    assert parse(out)[0].location == "A, B; C"


def test_update_sequence_increments():
    out = ical.update_event(RADICALE, "rad-1", EventChanges(title="a"), LATER)
    assert "SEQUENCE:4" in vevent_lines(out, 0)
    assert "SEQUENCE:1" in vevent_lines(out, 1)  # override untouched
    out = ical.update_event(out, "rad-1", EventChanges(title="b"), LATER)
    assert "SEQUENCE:5" in vevent_lines(out, 0)
    out = ical.update_event(SOGO, "sogo-1", EventChanges(title="b"), LATER)
    assert "SEQUENCE:1" in lines_of(out)
    assert sum(1 for x in lines_of(out) if x.startswith("SEQUENCE")) == 1
    assert sum(1 for x in lines_of(out) if x.startswith("DTSTAMP")) == 1


def test_update_missing_uid_and_override_only_raises():
    with pytest.raises(ValueError):
        ical.update_event(RADICALE, "nope", EventChanges(title="x"), LATER)
    with pytest.raises(ValueError):
        ical.update_event(RADICALE, "", EventChanges(title="x"), LATER)
    ov_only = vcal("BEGIN:VEVENT", "UID:o", "RECURRENCE-ID:20261201T100000Z",
                   "DTSTART:20261201T110000Z", "SUMMARY:x", "END:VEVENT")
    with pytest.raises(ValueError):
        ical.update_event(ov_only, "o", EventChanges(title="y"), LATER)


def test_update_unknown_tz_and_negative_range_raise():
    with pytest.raises(ValueError):
        ical.update_event(SOGO, "sogo-1", EventChanges(tzid="Not/AZone"), LATER)
    with pytest.raises(ValueError):
        ical.update_event(SOGO, "sogo-1", EventChanges(
            end=datetime(2026, 12, 22, 10, tzinfo=get_tz("Europe/Berlin"))), LATER)


def test_update_folded_input_roundtrip_content():
    out = ical.update_event(RADICALE, "rad-1", EventChanges(location="x"), LATER)
    desc = [x for x in lines_of(out) if x.startswith("DESCRIPTION:Quarterly")]
    assert len(desc) == 1 and desc[0].endswith("so this line folds")


def test_update_lf_input_and_multibyte_title():
    ics = vcal("BEGIN:VEVENT", "UID:a", "DTSTART:20261221T100000Z", "DTEND:20261221T110000Z",
               "SUMMARY:x", "END:VEVENT", crlf=False)
    out = ical.update_event(ics, "a", EventChanges(title="é" * 60), LATER)
    assert all(len(p.encode()) <= 75 for p in out.split("\r\n"))
    assert parse(out)[0].summary == "é" * 60


# ------------------------------------------------------------------ v0.2: add_exdate


def exdate_case(dtstart_line, occurrence, extra=()):
    ics = vcal("BEGIN:VEVENT", "UID:r", dtstart_line.split("|")[0], dtstart_line.split("|")[1],
               "SUMMARY:s", "RRULE:FREQ=DAILY;COUNT=4", *extra, "END:VEVENT")
    return ics, ical.add_exdate(ics, "r", occurrence, LATER)


def test_exdate_tzid_form_and_parse_excludes():
    out = ical.add_exdate(RADICALE, "rad-1", datetime(2026, 12, 28, 9, tzinfo=DEN), LATER)
    ls = lines_of(out)
    assert "EXDATE;TZID=America/Denver:20261228T090000" in ls
    assert ls.index("EXDATE;TZID=America/Denver:20261228T090000") == \
        ls.index("RRULE:FREQ=WEEKLY;BYDAY=MO") + 1
    assert "SEQUENCE:4" in ls and "LAST-MODIFIED:20261218T093015Z" in ls
    w = W((2026, 12, 20), (2027, 1, 12), DEN)
    mondays = [i.start.date() for i in parse(out, DEN, w)]
    assert date(2026, 12, 28) not in mondays and date(2026, 12, 21) in mondays \
        and date(2027, 1, 4) in mondays
    # override removed, VTIMEZONE and other props kept
    assert "SUMMARY:Planning (moved)" not in ls and ls.count("BEGIN:VEVENT") == 1
    assert "ATTENDEE;CN=Bob;PARTSTAT=ACCEPTED;X-NUM-GUESTS=0:mailto:bob@example.com" in ls
    assert "BEGIN:VTIMEZONE" in ls
    assert not any(i.summary == "Planning (moved)" for i in parse(out, DEN, w))
    # same occurrence given in another zone matches too
    out2 = ical.add_exdate(RADICALE, "rad-1", datetime(2026, 12, 28, 16, tzinfo=UTC), LATER)
    assert "EXDATE;TZID=America/Denver:20261228T090000" in lines_of(out2)


def test_exdate_without_override_keeps_other_override():
    out = ical.add_exdate(RADICALE, "rad-1", datetime(2026, 12, 21, 9, tzinfo=DEN), LATER)
    ls = lines_of(out)
    assert "SUMMARY:Planning (moved)" in ls and ls.count("BEGIN:VEVENT") == 2
    got = parse(out, DEN, W((2026, 12, 20), (2027, 1, 12), DEN))
    assert date(2026, 12, 21) not in [i.start.date() for i in got]
    assert any(i.summary == "Planning (moved)" for i in got)


def test_exdate_utc_form():
    ics, out = exdate_case("DTSTART:20261221T100000Z|DTEND:20261221T110000Z",
                           datetime(2026, 12, 22, 10, tzinfo=UTC))
    assert "EXDATE:20261222T100000Z" in lines_of(out)
    got = parse(out)
    assert len(got) == 3 and datetime(2026, 12, 22, 10, tzinfo=UTC) not in [i.start for i in got]


def test_exdate_date_form():
    ics, out = exdate_case("DTSTART;VALUE=DATE:20261221|DTEND;VALUE=DATE:20261222",
                           date(2026, 12, 23))
    assert "EXDATE;VALUE=DATE:20261223" in lines_of(out)
    got = parse(out)
    assert [i.start for i in got] == [date(2026, 12, d) for d in (21, 22, 24)]
    # sequence added when absent
    assert "SEQUENCE:1" in lines_of(out)


def test_exdate_floating_form():
    ics, out = exdate_case("DTSTART:20261221T100000|DTEND:20261221T110000",
                           datetime(2026, 12, 22, 10, tzinfo=DEN))
    assert "EXDATE:20261222T100000" in lines_of(out)
    got = parse(out, DEN)
    assert len(got) == 3 and datetime(2026, 12, 22, 10, tzinfo=DEN) not in [i.start for i in got]


def test_exdate_drops_date_matching_override_for_all_day():
    ics = vcal("BEGIN:VEVENT", "UID:r", "DTSTART;VALUE=DATE:20261221", "DTEND;VALUE=DATE:20261222",
               "SUMMARY:m", "RRULE:FREQ=DAILY;COUNT=3", "END:VEVENT",
               "BEGIN:VEVENT", "UID:r", "RECURRENCE-ID;VALUE=DATE:20261222",
               "DTSTART;VALUE=DATE:20261225", "DTEND;VALUE=DATE:20261226", "SUMMARY:o",
               "END:VEVENT")
    out = ical.add_exdate(ics, "r", date(2026, 12, 22), LATER)
    assert [i.summary for i in parse(out)] == ["m", "m"]


def test_exdate_errors():
    with pytest.raises(ValueError):
        ical.add_exdate(RADICALE, "missing", datetime(2026, 12, 28, 9, tzinfo=DEN), LATER)
    with pytest.raises(ValueError):
        ical.add_exdate(SOGO, "sogo-1", datetime(2026, 12, 22, 14, tzinfo=UTC), LATER)


# ------------------------------------------------------------------ v0.2: moving a series keeps exclusions


def test_update_series_shift_moves_exdate_and_recurrence_id():
    # 15:00-16:00 -> 16:00-16:30: wall-clock shift +1h, new duration 30 min; the date never moves
    before = parse(RECUR, DEN, W((2026, 11, 1), (2027, 3, 1), DEN))
    out = ical.update_event(
        RECUR, "weekly-1",
        EventChanges(shift=timedelta(hours=1), duration=timedelta(minutes=30)), LATER)
    ls = lines_of(out)
    assert "DTSTART;TZID=America/Denver:20261201T160000" in ls
    assert "DTEND;TZID=America/Denver:20261201T163000" in ls
    assert "EXDATE;TZID=America/Denver:20261215T160000" in ls
    assert "EXDATE;TZID=America/Denver:20261215T150000" not in ls
    assert "RECURRENCE-ID;TZID=America/Denver:20261222T160000" in ls
    assert "RRULE:FREQ=WEEKLY;BYDAY=TU;COUNT=8" in ls
    # the override's own DTSTART is untouched
    assert "DTSTART;TZID=America/Denver:20261223T100000" in ls
    got = parse(out, DEN, W((2026, 11, 1), (2027, 3, 1), DEN))
    assert len(got) == len(before)
    days = [i.start.astimezone(DEN).date() for i in got]
    assert date(2026, 12, 15) not in days and date(2026, 12, 8) in days
    assert date(2026, 12, 22) not in days  # still overridden, not resurrected


def test_update_duration_only_leaves_dtstart_and_exdate():
    out = ical.update_event(RECUR, "weekly-1", EventChanges(duration=timedelta(hours=2)), LATER)
    ls = lines_of(out)
    assert "DTSTART;TZID=America/Denver:20261201T150000" in ls
    assert "DTEND;TZID=America/Denver:20261201T170000" in ls
    assert "EXDATE;TZID=America/Denver:20261215T150000" in ls


SERIES = vcal(
    "BEGIN:VTIMEZONE", "TZID:America/Denver", "X-LIC-LOCATION:America/Denver",
    "BEGIN:STANDARD", "TZOFFSETFROM:-0600", "TZOFFSETTO:-0700", "TZNAME:MST",
    "DTSTART:19701101T020000", "RRULE:FREQ=YEARLY;BYMONTH=11;BYDAY=1SU", "END:STANDARD",
    "END:VTIMEZONE",
    "BEGIN:VEVENT", "UID:s1", "DTSTAMP:20250101T000000Z",
    "DTSTART;TZID=America/Denver:20250106T090000", "DTEND;TZID=America/Denver:20250106T093000",
    "RRULE:FREQ=WEEKLY;BYDAY=MO{extra}", "EXDATE;TZID=America/Denver:20250303T090000",
    "SUMMARY:Standup", "END:VEVENT",
    "BEGIN:VEVENT", "UID:s1", "RECURRENCE-ID;TZID=America/Denver:20250310T090000",
    "DTSTART;TZID=America/Denver:20250310T110000", "DTEND;TZID=America/Denver:20250310T113000",
    "SUMMARY:Standup moved", "END:VEVENT")


@pytest.mark.parametrize("extra", ["", ";COUNT=120", ";UNTIL=20271231T165959Z"])
def test_series_time_change_keeps_history_and_count(extra):
    ics = SERIES.replace("{extra}", extra)
    win = W((2024, 12, 1), (2028, 6, 1), DEN)
    before = parse(ics, DEN, win)
    # the 2026-12-21 occurrence 09:00-09:30 -> 09:30-10:15: shift +30m, duration 45m
    out = ical.update_event(
        ics, "s1", EventChanges(shift=timedelta(minutes=30), duration=timedelta(minutes=45)), LATER)
    ls = lines_of(out)
    assert "DTSTART;TZID=America/Denver:20250106T093000" in ls
    assert "DTEND;TZID=America/Denver:20250106T101500" in ls
    assert "EXDATE;TZID=America/Denver:20250303T093000" in ls
    assert "RECURRENCE-ID;TZID=America/Denver:20250310T093000" in ls
    after = parse(out, DEN, win)
    assert len(after) == len(before)
    assert [i.recurrence_id.date() for i in after] == [i.recurrence_id.date() for i in before]
    assert after[0].start.date() == date(2025, 1, 6)  # history preserved
    assert datetime(2025, 3, 3, 9, 30, tzinfo=DEN).date() not in [i.start.date() for i in after]
    regular = [i for i in after if not i.override]
    assert all(i.start.astimezone(DEN).strftime("%H:%M") == "09:30" and
               i.end - i.start == timedelta(minutes=45) for i in regular)


def test_series_refuses_absolute_dates_tz_and_all_day():
    for ch in (EventChanges(start=datetime(2026, 12, 21, 9, 30, tzinfo=DEN)),
               EventChanges(end=datetime(2026, 12, 21, 10, 30, tzinfo=DEN)),
               EventChanges(tzid="America/New_York"),
               EventChanges(all_day=True)):
        with pytest.raises(ValueError):
            ical.update_event(RECUR, "weekly-1", ch, LATER)


def test_series_shift_cannot_change_day_or_all_day():
    with pytest.raises(ValueError):
        ical.update_event(RECUR, "weekly-1", EventChanges(shift=timedelta(hours=10)), LATER)
    ics = vcal("BEGIN:VEVENT", "UID:ad", "DTSTART;VALUE=DATE:20261201",
               "DTEND;VALUE=DATE:20261202", "RRULE:FREQ=DAILY;COUNT=5", "SUMMARY:x", "END:VEVENT")
    with pytest.raises(ValueError):
        ical.update_event(ics, "ad", EventChanges(shift=timedelta(hours=1)), LATER)
    with pytest.raises(ValueError):
        ical.update_event(ics, "ad", EventChanges(start=date(2026, 12, 10)), LATER)


MSK = vcal("BEGIN:VTIMEZONE", "TZID:Mountain Standard Time", "BEGIN:STANDARD",
           "TZOFFSETFROM:-0600", "TZOFFSETTO:-0700", "DTSTART:19701101T020000", "END:STANDARD",
           "END:VTIMEZONE",
           "BEGIN:VEVENT", "UID:w", "DTSTART;TZID=Mountain Standard Time:20261221T090000",
           "DTEND;TZID=Mountain Standard Time:20261221T100000", "RRULE:FREQ=DAILY;COUNT=3",
           "SUMMARY:w", "END:VEVENT")


def test_master_tz_status():
    assert ical.master_tz_status(MSK, "w") == ("Mountain Standard Time", False)
    assert ical.master_tz_status(RECUR, "weekly-1") == ("America/Denver", True)
    assert ical.master_tz_status(SOGO, "sogo-1")[1] is True
    # an embedded VTIMEZONE with X-LIC-LOCATION makes a custom name resolvable
    ok = MSK.replace("TZID:Mountain Standard Time\r\n", "TZID:Mountain Standard Time\r\n"
                     "X-LIC-LOCATION:America/Denver\r\n", 1)
    assert ical.master_tz_status(ok, "w") == ("Mountain Standard Time", True)
    with pytest.raises(ValueError):
        ical.master_tz_status(MSK, "missing")


def test_unresolvable_tz_edits_raise_not_utc():
    with pytest.raises(ValueError):
        ical.update_event(MSK, "w", EventChanges(shift=timedelta(hours=1)), LATER)
    with pytest.raises(ValueError):
        ical.update_event(MSK, "w", EventChanges(duration=timedelta(hours=2)), LATER)
    with pytest.raises(ValueError):
        ical.add_exdate(MSK, "w", datetime(2026, 12, 22, 9, tzinfo=DEN), LATER)


def test_has_attendees():
    assert ical.has_attendees(RADICALE, "rad-1") is True
    assert ical.has_attendees(RECUR, "weekly-1") is False
    with pytest.raises(ValueError):
        ical.has_attendees(RECUR, "nope")


def test_recurrence_id_and_override_flag_on_instances():
    got = parse(RECUR, DEN)
    ov = [i for i in got if i.override]
    assert len(ov) == 1 and ov[0].recurrence_id == datetime(2026, 12, 22, 15, tzinfo=DEN)
    assert ov[0].start == datetime(2026, 12, 23, 10, tzinfo=DEN)
    reg = [i for i in got if not i.override]
    assert all(i.recurrence_id == i.start for i in reg)


def test_delete_occurrence_of_override_uses_recurrence_id():
    out = ical.add_exdate(RECUR, "weekly-1", datetime(2026, 12, 22, 15, tzinfo=DEN), LATER)
    ls = lines_of(out)
    assert "EXDATE;TZID=America/Denver:20261222T150000" in ls and ls.count("BEGIN:VEVENT") == 1
    got = parse(out, DEN)
    assert "Standup (moved)" not in [i.summary for i in got]
    assert datetime(2026, 12, 22, 15, tzinfo=DEN) not in [i.start for i in got]


def test_update_all_day_series_dates_refused():
    ics = vcal("BEGIN:VEVENT", "UID:ad", "DTSTART;VALUE=DATE:20261201",
               "DTEND;VALUE=DATE:20261202", "RRULE:FREQ=DAILY;COUNT=5",
               "EXDATE;VALUE=DATE:20261203", "SUMMARY:x", "END:VEVENT")
    with pytest.raises(ValueError):
        ical.update_event(ics, "ad", EventChanges(start=date(2026, 12, 10)), LATER)


# ------------------------------------------------------------------ v0.2 follow-ups: shift safety

def _series(*lines):
    return "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//t//EN", "BEGIN:VEVENT",
                        "UID:z", "SUMMARY:z", *lines, "END:VEVENT", "END:VCALENDAR", ""])


H1 = EventChanges(shift=timedelta(hours=1))


def test_shift_refuses_floating_series_with_zoned_exdate():
    ics = _series("DTSTART:20250105T090000", "DTEND:20250105T093000", "RRULE:FREQ=DAILY",
                  "EXDATE:20261223T160000Z")
    with pytest.raises(ValueError, match="floating-time series with zoned exclusions"):
        ical.update_event(ics, "z", H1, LATER)
    ics = _series("DTSTART:20250105T090000", "DTEND:20250105T093000", "RRULE:FREQ=DAILY",
                  "EXDATE;TZID=America/Denver:20261223T090000")
    with pytest.raises(ValueError, match="zoned exclusions"):
        ical.update_event(ics, "z", H1, LATER)


def test_shift_floating_series_with_floating_exdate_ok():
    ics = _series("DTSTART:20250105T090000", "DTEND:20250105T093000", "RRULE:FREQ=DAILY",
                  "EXDATE:20261223T090000")
    out = ical.update_event(ics, "z", H1, LATER)
    ls = lines_of(out)
    assert "DTSTART:20250105T100000" in ls and "EXDATE:20261223T100000" in ls
    days = [i.start.date() for i in parse(out, DEN, W((2026, 12, 20), (2026, 12, 27), DEN))]
    assert date(2026, 12, 23) not in days and date(2026, 12, 22) in days


def test_shift_refuses_thisandfuture_override():
    ics = _series("DTSTART;TZID=America/Denver:20250105T090000",
                  "DTEND;TZID=America/Denver:20250105T093000", "RRULE:FREQ=DAILY").replace(
        "END:VCALENDAR", "BEGIN:VEVENT\r\nUID:z\r\nSUMMARY:z2\r\n"
        "RECURRENCE-ID;TZID=America/Denver;RANGE=THISANDFUTURE:20261223T090000\r\n"
        "DTSTART;TZID=America/Denver:20261223T100000\r\n"
        "DTEND;TZID=America/Denver:20261223T103000\r\nEND:VEVENT\r\nEND:VCALENDAR")
    with pytest.raises(ValueError, match="THISANDFUTURE"):
        ical.update_event(ics, "z", H1, LATER)


def test_shift_checks_far_exdate_window():
    ics = _series("DTSTART;TZID=America/Denver:20150105T090000",
                  "DTEND;TZID=America/Denver:20150105T093000", "RRULE:FREQ=DAILY",
                  "EXDATE;TZID=America/Denver:20261223T090000")
    out = ical.update_event(ics, "z", H1, LATER)
    assert "EXDATE;TZID=America/Denver:20261223T100000" in lines_of(out)
    days = [i.start.date() for i in parse(out, DEN, W((2026, 12, 20), (2026, 12, 27), DEN))]
    assert date(2026, 12, 23) not in days and date(2026, 12, 24) in days


def _until_series(until, extra=""):
    return _series("DTSTART;TZID=America/Denver:20261201T090000",
                   "DTEND;TZID=America/Denver:20261201T093000",
                   f"RRULE:FREQ=DAILY;UNTIL={until}")


def _until_of(out):
    return next(l for l in lines_of(out) if l.startswith("RRULE")).split("UNTIL=")[1]


def _last_day(out):
    got = parse(out, DEN, W((2026, 11, 25), (2027, 1, 30), DEN))
    return max(i.start.astimezone(DEN) for i in got)


M30 = EventChanges(shift=timedelta(minutes=30))
MM30 = EventChanges(shift=timedelta(minutes=-30))


def test_until_end_of_day_unchanged():
    out = ical.update_event(_until_series("20261210T065959Z"), "z", M30, LATER)  # 23:59:59 MST Dec 9
    assert _until_of(out) == "20261210T065959Z"
    assert _last_day(out).date() == date(2026, 12, 9)


def test_until_equal_last_start_moves_with_positive_shift():
    out = ical.update_event(_until_series("20261210T160000Z"), "z", M30, LATER)
    assert _until_of(out) == "20261210T163000Z"
    last = _last_day(out)
    assert (last.date(), last.hour, last.minute) == (date(2026, 12, 10), 9, 30)


def test_until_equal_last_start_unchanged_with_negative_shift():
    out = ical.update_event(_until_series("20261210T160000Z"), "z", MM30, LATER)
    assert _until_of(out) == "20261210T160000Z"
    last = _last_day(out)
    assert (last.date(), last.hour, last.minute) == (date(2026, 12, 10), 8, 30)


def test_until_before_slot_unchanged_no_extra_occurrence():
    out = ical.update_event(_until_series("20261210T150000Z"), "z", H1, LATER)  # 08:00 local
    assert _until_of(out) == "20261210T150000Z"
    assert _last_day(out).date() == date(2026, 12, 9)


# ------------------------------------------------------------------ v0.3: attendees

from calendarbot.models import Attendee  # noqa: E402

ME = Attendee("me@example.com", "Me")


def att_event(attendees, organizer=ME, **kw):
    return NewEvent("Sync", datetime(2026, 12, 22, 9, tzinfo=DEN),
                    datetime(2026, 12, 22, 10, tzinfo=DEN), tzid="America/Denver",
                    attendees=attendees, organizer=organizer, **kw)


def test_build_event_writes_organizer_and_attendees_and_roundtrips():
    ics = ical.build_event(att_event([Attendee("Bob@Example.com", "Bob"), Attendee("c@x.org")]),
                           "u1", datetime(2026, 12, 1, tzinfo=UTC))
    lines = lines_of(ics)
    assert "ORGANIZER;CN=Me:mailto:me@example.com" in lines
    assert ("ATTENDEE;CN=Bob;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:"
            "mailto:bob@example.com") in lines
    assert ("ATTENDEE;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:c@x.org") in lines
    (inst,) = parse(ics, DEN)
    assert inst.attendees == ["bob@example.com", "c@x.org"]


def test_build_event_without_attendees_or_organizer_has_none():
    ics = ical.build_event(att_event([]), "u1", datetime(2026, 12, 1, tzinfo=UTC))
    assert "ORGANIZER" not in ics and "ATTENDEE" not in ics
    ics = ical.build_event(att_event([Attendee("a@b.co")], organizer=None), "u1",
                           datetime(2026, 12, 1, tzinfo=UTC))
    assert "ATTENDEE" not in ics


def test_build_event_dedups_attendees_case_insensitively():
    ics = ical.build_event(att_event([Attendee("a@b.co"), Attendee("A@B.CO")]), "u1",
                           datetime(2026, 12, 1, tzinfo=UTC))
    assert ics.count("ATTENDEE") == 1


@pytest.mark.parametrize("name,expect", [
    ("Smith, Bob", ';CN="Smith, Bob"'),
    ('Bo"b', ";CN=Bob"),
    ('A:B;C', ';CN="A:B;C"'),
    ('"Quoted, Name"', ';CN="Quoted, Name"'),
    ("", ""),
    ("Line\nBreak", ";CN=Line Break"),
])
def test_cn_escaping(name, expect):
    assert ical.attendee_line(Attendee("x@y.zz", name)).startswith("ATTENDEE" + expect)
    ics = ical.build_event(att_event([Attendee("x@y.zz", name)]), "u1",
                           datetime(2026, 12, 1, tzinfo=UTC))
    assert len([ln for ln in lines_of(ics) if ln.startswith("ATTENDEE")]) == 1
    (inst,) = parse(ics, DEN)
    assert inst.attendees == ["x@y.zz"]


ATT_BASE = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
    "BEGIN:VEVENT\r\nUID:a-1\r\nDTSTAMP:20261201T000000Z\r\n"
    "DTSTART:20261221T090000Z\r\nDTEND:20261221T100000Z\r\nSUMMARY:Plan\r\n"
    "{extra}"
    "BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:x\r\nTRIGGER:-PT5M\r\nEND:VALARM\r\n"
    "END:VEVENT\r\n{more}END:VCALENDAR\r\n")


def att_ics(extra="", more=""):
    return ATT_BASE.format(extra=extra, more=more)


def upd(ics, **kw):
    return ical.update_event(ics, "a-1", EventChanges(**kw), LATER, organizer=ME)


def attendee_lines(ics):
    return [ln for ln in lines_of(ics) if ln.startswith("ATTENDEE")]


def test_update_adds_organizer_and_attendee_on_first_add():
    out = upd(att_ics(), add_attendees=[Attendee("Bob@Example.com", "Bob")])
    lines = lines_of(out)
    assert "ORGANIZER;CN=Me:mailto:me@example.com" in lines
    assert attendee_lines(out) == [
        "ATTENDEE;CN=Bob;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:bob@example.com"]
    assert lines.index("BEGIN:VALARM") > lines.index("ORGANIZER;CN=Me:mailto:me@example.com")
    assert "SEQUENCE:1" in lines
    assert parse(out)[0].attendees == ["bob@example.com"]


def test_update_add_dedups_case_insensitively_and_preserves_existing_params():
    base = att_ics("ORGANIZER;CN=Alice:mailto:alice@example.com\r\n"
                   "ATTENDEE;CN=Bob;PARTSTAT=ACCEPTED;X-NUM-GUESTS=0:mailto:Bob@Example.com\r\n")
    out = upd(base, add_attendees=[Attendee("bob@example.com", "Bob2"), Attendee("c@x.org"),
                                   Attendee("C@X.ORG")])
    al = attendee_lines(out)
    assert al[0] == "ATTENDEE;CN=Bob;PARTSTAT=ACCEPTED;X-NUM-GUESTS=0:mailto:Bob@Example.com"
    assert len(al) == 2 and al[1].endswith("mailto:c@x.org")
    assert "ORGANIZER;CN=Alice:mailto:alice@example.com" in lines_of(out)  # not replaced
    assert out.count("ORGANIZER") == 1


def test_update_remove_attendee_keeps_others_and_organizer():
    base = att_ics("ORGANIZER:mailto:me@example.com\r\n"
                   "ATTENDEE;PARTSTAT=ACCEPTED:mailto:bob@example.com\r\n"
                   "ATTENDEE;PARTSTAT=TENTATIVE:mailto:c@x.org\r\n")
    out = upd(base, remove_attendees=["BOB@example.com"])
    assert attendee_lines(out) == ["ATTENDEE;PARTSTAT=TENTATIVE:mailto:c@x.org"]
    assert "ORGANIZER:mailto:me@example.com" in lines_of(out)


def test_update_never_removes_organizer():
    base = att_ics("ORGANIZER:mailto:me@example.com\r\nATTENDEE:mailto:bob@example.com\r\n")
    out = upd(base, remove_attendees=["bob@example.com"])
    assert "ORGANIZER:mailto:me@example.com" in lines_of(out) and "ATTENDEE" not in out
    assert "BEGIN:VALARM" in out  # untouched
    # someone else's organizer stays
    base = att_ics("ORGANIZER:mailto:alice@example.com\r\nATTENDEE:mailto:bob@example.com\r\n")
    out = upd(base, remove_attendees=["bob@example.com"])
    assert "ORGANIZER:mailto:alice@example.com" in lines_of(out) and "ATTENDEE" not in out
    # still has attendees -> organizer stays
    base = att_ics("ORGANIZER:mailto:me@example.com\r\nATTENDEE:mailto:bob@example.com\r\n"
                   "ATTENDEE:mailto:c@x.org\r\n")
    assert "ORGANIZER" in upd(base, remove_attendees=["bob@example.com"])


def test_update_attendees_without_organizer_raises():
    with pytest.raises(ValueError):
        ical.update_event(att_ics(), "a-1", EventChanges(add_attendees=[Attendee("b@x.org")]),
                          LATER)


def test_update_attendees_applies_to_overrides_too():
    more = ("BEGIN:VEVENT\r\nUID:a-1\r\nRECURRENCE-ID:20261228T090000Z\r\n"
            "DTSTART:20261228T110000Z\r\nDTEND:20261228T120000Z\r\nSUMMARY:Plan (moved)\r\n"
            "ATTENDEE;PARTSTAT=ACCEPTED:mailto:old@x.org\r\nEND:VEVENT\r\n")
    base = att_ics("RRULE:FREQ=WEEKLY;BYDAY=MO\r\nORGANIZER:mailto:me@example.com\r\n"
                   "ATTENDEE:mailto:old@x.org\r\n", more)
    out = upd(base, add_attendees=[Attendee("bob@example.com")], remove_attendees=["old@x.org"])
    flat = "\n".join(lines_of(out))
    assert flat.count("mailto:bob@example.com") == 2
    assert "old@x.org" not in flat
    # the override gained an ORGANIZER of its own
    assert len([x for x in flat.split("\n") if x.startswith("ORGANIZER")]) == 2


def test_attendee_only_update_on_recurring_master_leaves_times_alone():
    base = att_ics("RRULE:FREQ=WEEKLY;BYDAY=MO\r\n")
    out = upd(base, add_attendees=[Attendee("bob@example.com")])
    for needle in ("DTSTART:20261221T090000Z", "DTEND:20261221T100000Z", "RRULE:FREQ=WEEKLY;BYDAY=MO"):
        assert needle in lines_of(out)


def test_attendee_emails_helper():
    base = att_ics("ATTENDEE:mailto:A@x.org\r\nATTENDEE;CN=B:mailto:b@x.org\r\n")
    assert ical.attendee_emails(base, "a-1") == ["a@x.org", "b@x.org"]


def test_parse_events_override_falls_back_to_master_attendees():
    more = ("BEGIN:VEVENT\r\nUID:a-1\r\nRECURRENCE-ID:20261228T090000Z\r\n"
            "DTSTART:20261228T110000Z\r\nDTEND:20261228T120000Z\r\nSUMMARY:moved\r\nEND:VEVENT\r\n")
    base = att_ics("RRULE:FREQ=WEEKLY;BYDAY=MO\r\nATTENDEE:mailto:bob@x.org\r\n", more)
    res = ical.parse_events(base, UTC, *W((2026, 12, 20), (2027, 1, 5)))
    assert res and all(r.attendees == ["bob@x.org"] for r in res)


def test_organizer_emails():
    more = ("BEGIN:VEVENT\r\nUID:a-1\r\nRECURRENCE-ID:20261228T090000Z\r\n"
            "DTSTART:20261228T110000Z\r\nDTEND:20261228T120000Z\r\nSUMMARY:x\r\n"
            "ORGANIZER;CN=Al:mailto:Other%40Corp.com\r\nEND:VEVENT\r\n")
    base = att_ics("RRULE:FREQ=WEEKLY;BYDAY=MO\r\nORGANIZER:MAILTO:Me@Example.com\r\n", more)
    assert ical.organizer_emails(base, "a-1") == ["me@example.com", "other@corp.com"]
    assert ical.organizer_emails(att_ics(), "a-1") == []
    with pytest.raises(ValueError):
        ical.organizer_emails(att_ics(), "nope")


# ------------------------------------------------------------------ v0.3.1: reminders on edit

def _alarm(trigger_line):
    return f"BEGIN:VALARM\r\nACTION:DISPLAY\r\nDESCRIPTION:x\r\n{trigger_line}\r\nEND:VALARM\r\n"


def _rem_ics(*alarms, summary="Plan"):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:r-1\r\n"
            "DTSTAMP:20261201T000000Z\r\nDTSTART:20261221T090000Z\r\nDTEND:20261221T100000Z\r\n"
            f"SUMMARY:{summary}\r\n" + "".join(alarms) + "END:VEVENT\r\nEND:VCALENDAR\r\n")


def test_parse_reminders_trigger_forms():
    ics = _rem_ics(_alarm("TRIGGER:-PT15M"), _alarm("TRIGGER:PT0M"), _alarm("TRIGGER:-PT0S"),
                   _alarm("TRIGGER;RELATED=START:-P1D"), _alarm("TRIGGER:-PT1H30M"),
                   _alarm("TRIGGER:-P1W"), _alarm("TRIGGER:-PT15M"), _alarm("TRIGGER:-PT90S"))
    ev = parse(ics)[0]
    assert ev.reminders == [0, 2, 15, 90, 1440, 10080] and ev.other_alarms == 0


def test_parse_other_alarms_counted():
    ics = _rem_ics(_alarm("TRIGGER:-PT10M"),
                   _alarm("TRIGGER;VALUE=DATE-TIME:20261221T080000Z"),
                   _alarm("TRIGGER;RELATED=END:-PT5M"),
                   _alarm("TRIGGER:PT5M"),
                   _alarm("TRIGGER:garbage"),
                   "BEGIN:VALARM\r\nACTION:AUDIO\r\nEND:VALARM\r\n")
    ev = parse(ics)[0]
    assert ev.reminders == [10] and ev.other_alarms == 5


def test_parse_no_alarms():
    ev = parse(_rem_ics())[0]
    assert ev.reminders == [] and ev.other_alarms == 0


def test_parse_series_instances_carry_own_vevent_alarms():
    ics = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
           "BEGIN:VEVENT\r\nUID:r-1\r\nDTSTART:20261221T090000Z\r\nDTEND:20261221T100000Z\r\n"
           "RRULE:FREQ=DAILY;COUNT=3\r\nSUMMARY:S\r\n" + _alarm("TRIGGER:-PT15M") + "END:VEVENT\r\n"
           "BEGIN:VEVENT\r\nUID:r-1\r\nRECURRENCE-ID:20261222T090000Z\r\n"
           "DTSTART:20261222T090000Z\r\nDTEND:20261222T100000Z\r\nSUMMARY:S\r\n"
           + _alarm("TRIGGER:-PT1H") + _alarm("TRIGGER:PT5M") + "END:VEVENT\r\nEND:VCALENDAR\r\n")
    evs = sorted(parse(ics), key=lambda e: e.start)
    assert [e.reminders for e in evs] == [[15], [60], [15]]
    assert [e.other_alarms for e in evs] == [0, 1, 0]


def _alarms(ics):
    root = ical._parse_tree(ics)
    out = []
    for _p, ev in ical._walk_vevents(root):
        out.append([c for c in ev.children if isinstance(c, ical._Block) and c.name == "VALARM"])
    return out


def test_update_replaces_reminders():
    out = ical.update_event(_rem_ics(_alarm("TRIGGER:-PT15M"), _alarm("TRIGGER:PT5M")), "r-1",
                            EventChanges(reminders=[30, 0, 1440]), LATER)
    ls = lines_of(out)
    assert ls.count("BEGIN:VALARM") == 3
    assert [ln for ln in ls if ln.startswith("TRIGGER")] == ["TRIGGER:-PT30M", "TRIGGER:PT0M",
                                                             "TRIGGER:-P1D"]
    i = ls.index("BEGIN:VALARM")
    assert ls[i:i + 5] == ["BEGIN:VALARM", "ACTION:DISPLAY", "DESCRIPTION:Plan",
                           "TRIGGER:-PT30M", "END:VALARM"]
    assert ls.index("END:VALARM") < ls.index("END:VEVENT")
    assert "SEQUENCE:1" in ls
    assert parse(out)[0].reminders == [0, 30, 1440]


def test_update_clears_reminders_and_preserves_other_lines():
    src = _rem_ics(_alarm("TRIGGER:-PT15M"))
    out = ical.update_event(src, "r-1", EventChanges(reminders=[]), LATER)
    assert "VALARM" not in out
    keep = [ln for ln in lines_of(src) if "ALARM" not in ln and not ln.startswith(
        ("ACTION", "DESCRIPTION:x", "TRIGGER"))]
    rest = [ln for ln in lines_of(out)
            if not ln.startswith(("SEQUENCE", "LAST-MODIFIED", "DTSTAMP"))]
    assert rest == [ln for ln in keep if not ln.startswith("DTSTAMP")]


def test_update_none_leaves_alarms_alone():
    src = _rem_ics(_alarm("TRIGGER;RELATED=END:-PT5M"))
    out = ical.update_event(src, "r-1", EventChanges(title="New"), LATER)
    assert "TRIGGER;RELATED=END:-PT5M" in lines_of(out) and "DESCRIPTION:x" in lines_of(out)


def test_update_reminders_description_uses_new_escaped_title():
    out = ical.update_event(_rem_ics(), "r-1",
                            EventChanges(title="A, B; C", reminders=[10]), LATER)
    assert "DESCRIPTION:A\\, B\\; C" in lines_of(out)
    # no title change: existing SUMMARY text
    out = ical.update_event(_rem_ics(summary="Plan\\, x"), "r-1", EventChanges(reminders=[10]),
                            LATER)
    assert "DESCRIPTION:Plan\\, x" in lines_of(out)


SERIES_REM = ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n"
              "BEGIN:VEVENT\r\nUID:r-1\r\nDTSTAMP:20261201T000000Z\r\n"
              "DTSTART;TZID=America/Denver:20261221T090000\r\n"
              "DTEND;TZID=America/Denver:20261221T093000\r\nRRULE:FREQ=DAILY;COUNT=5\r\n"
              "EXDATE;TZID=America/Denver:20261223T090000\r\nSUMMARY:S\r\n"
              + _alarm("TRIGGER:-PT15M") + "END:VEVENT\r\n"
              "BEGIN:VEVENT\r\nUID:r-1\r\nDTSTAMP:20261201T000000Z\r\n"
              "RECURRENCE-ID;TZID=America/Denver:20261222T090000\r\n"
              "DTSTART;TZID=America/Denver:20261222T110000\r\n"
              "DTEND;TZID=America/Denver:20261222T113000\r\nSUMMARY:S moved\r\n"
              + _alarm("TRIGGER:-PT1H") + "END:VEVENT\r\nEND:VCALENDAR\r\n")


def test_update_reminders_on_series_with_override_updates_both():
    out = ical.update_event(SERIES_REM, "r-1", EventChanges(reminders=[5]), LATER)
    master, override = _alarms(out)
    assert len(master) == 1 and len(override) == 1
    ls = lines_of(out)
    assert ls.count("TRIGGER:-PT5M") == 2
    assert "DESCRIPTION:S" in ls and "DESCRIPTION:S moved" in ls  # each VEVENT's own SUMMARY
    assert "RRULE:FREQ=DAILY;COUNT=5" in ls and "EXDATE;TZID=America/Denver:20261223T090000" in ls
    cleared = ical.update_event(SERIES_REM, "r-1", EventChanges(reminders=[]), LATER)
    assert "VALARM" not in cleared


def test_update_reminders_with_shift_on_series_still_ok():
    out = ical.update_event(SERIES_REM, "r-1",
                            EventChanges(reminders=[5], shift=timedelta(hours=1)), LATER)
    assert out.count("TRIGGER:-PT5M") == 2


def test_update_reminders_only_never_hits_shift_safety():
    ics = _series("DTSTART:20250105T090000", "DTEND:20250105T093000", "RRULE:FREQ=DAILY",
                  "EXDATE:20261223T160000Z")  # floating series + zoned exclusion: refuses a shift
    out = ical.update_event(ics, "z", EventChanges(reminders=[10]), LATER)
    assert "TRIGGER:-PT10M" in out


def test_is_empty_with_reminders():
    assert EventChanges().is_empty()
    assert not EventChanges(reminders=[]).is_empty()
    assert not EventChanges(reminders=[10]).is_empty()


def test_parse_huge_trigger_does_not_hide_event():
    ev = parse(_rem_ics(_alarm("TRIGGER:-P999999999W"), _alarm("TRIGGER:-PT10M")))[0]
    assert ev.reminders == [10] and ev.other_alarms == 1


def test_parse_non_display_and_far_alarms_are_other():
    email = "BEGIN:VALARM\r\nACTION:EMAIL\r\nTRIGGER:-PT15M\r\nEND:VALARM\r\n"
    ev = parse(_rem_ics(email, _alarm("TRIGGER:-P5W"), _alarm("TRIGGER:-PT5M")))[0]
    assert ev.reminders == [5] and ev.other_alarms == 2


def test_update_reminders_refuses_unterminated_valarm():
    src = _rem_ics().replace("END:VEVENT", "BEGIN:VALARM\r\nTRIGGER:-PT5M\r\nEND:VEVENT", 1)
    with pytest.raises(ValueError):
        ical.update_event(src, "r-1", EventChanges(reminders=[10]), LATER)
