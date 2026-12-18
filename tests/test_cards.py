import re
from datetime import date, datetime

from calendarbot.cards import (FOOTER, mention_regex, normalize_reaction, parse_yes_no,
                               render_card, render_card_final)
from calendarbot.models import Calendar, EventInstance, NewEvent, Proposal
from calendarbot.tz import get_tz

DEN = get_tz("America/Denver")
TOK = get_tz("Asia/Tokyo")
CAL = Calendar("https://x/p/", "Personal")


def prop(event, conflicts=()):
    return Proposal(event=event, calendar=CAL, conflicts=list(conflicts))


def timed(tz, tzid, h1=15, h2=16, **kw):
    return NewEvent("Dentist", datetime(2026, 12, 22, h1, tzinfo=tz),
                    datetime(2026, 12, 22, h2, tzinfo=tz), tzid=tzid, **kw)


def test_timed_card():
    plain, html = render_card(prop(timed(DEN, "America/Denver", location="Main St")),
                              "America/Denver")
    assert "Tue 2026-12-22 15:00–16:00 (America/Denver)" in plain
    assert "Dentist" in plain and "Main St" in plain and "Personal" in plain
    assert plain.endswith(FOOTER)
    assert "<b>Dentist</b>" in html
    assert " = " not in plain


def test_other_tz_shows_conversion():
    plain, _ = render_card(prop(timed(TOK, "Asia/Tokyo", 15, 16)), "America/Denver")
    assert "Tue 2026-12-22 15:00–16:00 (Asia/Tokyo)" in plain
    assert "Mon 2026-12-21 23:00 – Tue 2026-12-22 00:00 (America/Denver)" in plain


def test_all_day_single_and_range():
    one = NewEvent("Holiday", date(2026, 12, 25), date(2026, 12, 26), all_day=True)
    plain, _ = render_card(prop(one), "America/Denver")
    assert "Fri 2026-12-25 (all day)" in plain
    many = NewEvent("Trip", date(2026, 12, 25), date(2026, 12, 28), all_day=True)
    plain, _ = render_card(prop(many), "America/Denver")
    assert "Fri 2026-12-25 – Sun 2026-12-27 (all day)" in plain


def test_conflicts_capped_and_escaped():
    cs = [EventInstance("u", f"<c{i}>", datetime(2026, 12, 22, 15, tzinfo=DEN),
                        datetime(2026, 12, 22, 16, tzinfo=DEN)) for i in range(7)]
    plain, html = render_card(prop(timed(DEN, "America/Denver"), cs), "America/Denver")
    assert plain.count("- <c") == 5 and "2 more" in plain
    assert "&lt;c0&gt;" in html and "<c0>" not in html


def test_final_card_has_no_footer():
    plain, html = render_card_final(prop(timed(DEN, "America/Denver")), "❌ Cancelled",
                                    "America/Denver")
    assert "React" not in plain and plain.endswith("❌ Cancelled")
    assert "React" not in html


def test_normalize_reaction():
    for k in ("👍", "👍️", "✅", "✔️", "👌"):
        assert normalize_reaction(k) == "confirm"
    for k in ("❌", "❌️", "👎", "🚫"):
        assert normalize_reaction(k) == "cancel"
    assert normalize_reaction("👍🏽") == "confirm" and normalize_reaction("👍\U0001F3FF") == "confirm"
    assert normalize_reaction("🎉") is None and normalize_reaction(None) is None


def test_parse_yes_no():
    for t in ("yes", "Y", " Yep ", "CONFIRM", "add it", "do it", "👍", "yes!"):
        assert parse_yes_no(t) == "confirm", t
    for t in ("no", "N", "nope", "Cancel", "❌", "👎"):
        assert parse_yes_no(t) == "cancel", t
    for t in ("yes please add it tomorrow", "maybe", "", "okay then", "ok", "no way"):
        assert parse_yes_no(t) is None, t
    assert parse_yes_no("Calendar Agent: yes", "Calendar Agent") == "confirm"
    assert parse_yes_no("@Calendar Agent no", "Calendar Agent") == "cancel"


def test_mention_regex_escapes():
    rx = mention_regex("Cal (bot)+")
    assert rx.search("hey Cal (bot)+, add this")
    assert not rx.search("hey Cal botttt")
    assert mention_regex("cal").search("@Cal: hi")
    assert not mention_regex("cal").search("calendar")


def test_description_on_card_and_truncation():
    ev = timed(DEN, "America/Denver", description="Bring forms")
    plain, html = render_card(prop(ev), "America/Denver")
    assert "📝 Bring forms" in plain and "📝 Bring forms" in html and "truncated" not in plain
    ev = timed(DEN, "America/Denver", description="x" * 400)
    plain, _ = render_card(prop(ev), "America/Denver")
    assert "📝 " + "x" * 300 in plain and "x" * 301 not in plain and "(truncated)" in plain
