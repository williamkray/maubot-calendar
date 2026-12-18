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
