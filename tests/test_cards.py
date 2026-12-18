import re
from datetime import date, datetime, timedelta

from calendarbot.cards import (FOOTER, FOOTER_CONFIRM, mention_regex, normalize_reaction, parse_yes_no,
                               render_card, render_card_final)
from calendarbot.models import (Calendar, EventChanges, EventInstance, EventRef, NewEvent,
                                Proposal)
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
    assert "📝 " + "x" * 300 in plain and "x" * 301 not in plain and "… (+100 more chars)" in plain


# ------------------------------------------------------------------ v0.2

def before(recurring=False, **kw):
    d = dict(uid="u", summary="Dentist", start=datetime(2026, 12, 22, 15, tzinfo=DEN),
             end=datetime(2026, 12, 22, 16, tzinfo=DEN), location="Main St", recurring=recurring,
             rrule="FREQ=WEEKLY;BYDAY=TU" if recurring else "", href="https://x/p/u.ics")
    d.update(kw)
    return EventInstance(**d)


def test_create_card_recurrence_and_reminders():
    ev = timed(DEN, "America/Denver", rrule="FREQ=WEEKLY;BYDAY=TU;COUNT=4",
               reminders=[30, 0, 60, 1440])
    plain, html = render_card(prop(ev), "America/Denver")
    assert "🔁 " in plain and "Tue" in plain
    for line in ("⏰ 30 min before", "⏰ at the start", "⏰ 1 hour before", "⏰ 1 day before"):
        assert line in plain and line in html
    assert plain.endswith(FOOTER)


def test_update_card_changed_fields_only():
    b = before()
    ev = NewEvent("Dentist", datetime(2026, 12, 22, 16, tzinfo=DEN),
                  datetime(2026, 12, 22, 17, tzinfo=DEN), tzid="America/Denver", location="Main St")
    p = Proposal(event=ev, calendar=CAL, action="update", before=b,
                 changes=EventChanges(start=ev.start), scope="series")
    plain, html = render_card(p, "America/Denver")
    assert plain.splitlines()[0] == "✏️ Edit: Dentist"
    assert "Tue 2026-12-22 15:00–16:00 (America/Denver) → Tue 2026-12-22 16:00–17:00" in plain
    assert "Main St" not in plain and "Title:" not in plain and "series" not in plain
    assert plain.endswith(FOOTER_CONFIRM) and "<b>Dentist</b>" in html


def test_update_card_title_location_recurring_and_escaping():
    b = before(recurring=True, summary="<Standup>")
    ev = NewEvent("New & Better", b.start, b.end, tzid="America/Denver", location="")
    p = Proposal(event=ev, calendar=CAL, action="update", before=b, scope="series",
                 changes=EventChanges(title="New & Better", location=""))
    plain, html = render_card(p, "America/Denver")
    assert "Title: <Standup> → New & Better" in plain and "📍 Main St → (none)" in plain
    assert "(entire series, " in plain and "🕐" not in plain and "🕒" not in plain
    assert "&lt;Standup&gt;" in html and "New &amp; Better" in html and "<Standup>" not in html


def test_delete_card_simple_occurrence_series():
    b = before()
    p = Proposal(event=timed(DEN, "America/Denver"), calendar=CAL, action="delete", before=b,
                 target=EventRef("Personal", b.href, "u"), scope="series")
    plain, _ = render_card(p, "America/Denver")
    assert plain.splitlines()[0] == "🗑 Delete: Dentist"
    assert "Tue 2026-12-22 15:00–16:00" in plain and "only" not in plain and "series" not in plain
    assert plain.endswith(FOOTER_CONFIRM)

    rb = before(recurring=True)
    ref = EventRef("Personal", rb.href, "u", rb.start, True)
    p = Proposal(event=timed(DEN, "America/Denver"), calendar=CAL, action="delete", before=rb,
                 target=ref, scope="occurrence")
    plain, _ = render_card(p, "America/Denver")
    assert "only Tue 2026-12-22" in plain
    p.scope = "series"
    plain, _ = render_card(p, "America/Denver")
    assert "entire series (" in plain and "Tue" in plain


def test_final_status_for_update_delete():
    b = before()
    p = Proposal(event=timed(DEN, "America/Denver"), calendar=CAL, action="delete", before=b)
    plain, html = render_card_final(p, "🗑 Deleted by Alex", "America/Denver")
    assert plain.endswith("🗑 Deleted by Alex") and "React" not in plain and "Delete: Dentist" in plain


def test_series_update_card_shows_time_of_day_change():
    b = before(recurring=True, start=datetime(2026, 12, 21, 9, tzinfo=DEN),
               end=datetime(2026, 12, 21, 9, 30, tzinfo=DEN), rrule="FREQ=WEEKLY;BYDAY=MO")
    ev = NewEvent("Dentist", datetime(2026, 12, 21, 9, 30, tzinfo=DEN),
                  datetime(2026, 12, 21, 10, 15, tzinfo=DEN), tzid="America/Denver",
                  location="Main St", rrule=b.rrule)
    p = Proposal(event=ev, calendar=CAL, action="update", before=b, scope="series",
                 changes=EventChanges(shift=timedelta(minutes=30), duration=timedelta(minutes=45)))
    plain, _ = render_card(p, "America/Denver")
    assert "🕒 09:00–09:30 → 09:30–10:15 (entire series, " in plain
    assert "2026" not in plain  # a time-of-day change, not a move to a date


def test_update_card_shows_full_new_description_and_create_clip_count():
    b = before(description="old")
    new = "n" * 1500
    ev = NewEvent("Dentist", b.start, b.end, tzid="America/Denver", description=new)
    p = Proposal(event=ev, calendar=CAL, action="update", before=b, scope="series",
                 changes=EventChanges(description=new))
    plain, _ = render_card(p, "America/Denver")
    assert "📝 old → " + new in plain
