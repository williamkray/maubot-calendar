"""Live eval of the real agent prompt/tool schemas against a DO model. Opt-in:
DO_API_KEY=... scripts/test.sh -q -m live tests/test_model_eval.py"""
import json
import os
from datetime import datetime

import aiohttp
import pytest

from calendarbot.agent import TOOLS, Agent, build_system_prompt
from calendarbot.llm import make_backend
from calendarbot.models import Attendee, Calendar, EventInstance, EventRef
from calendarbot.service import event_id
from calendarbot.tz import get_tz

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not os.environ.get("DO_API_KEY"), reason="DO_API_KEY not set")]

MODEL = os.environ.get("EVAL_MODEL", "deepseek-v4.1-flash-1214")
DEN = get_tz("America/Denver")
NOW = datetime(2026, 12, 17, 16, 15, tzinfo=DEN)
CAL = Calendar("https://x/p/", "Personal")
WORK = Calendar("https://x/w/", "Work")


def _ics(inst):
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "BEGIN:VEVENT", f"UID:{inst.uid}",
             f"DTSTART;TZID=America/Denver:{inst.start.strftime('%Y%m%dT%H%M%S')}",
             f"DTEND;TZID=America/Denver:{inst.end.strftime('%Y%m%dT%H%M%S')}",
             f"SUMMARY:{inst.summary}"]
    if inst.rrule:
        lines.append(f"RRULE:{inst.rrule}")
    return "\r\n".join(lines + ["END:VEVENT", "END:VCALENDAR", ""])


class Svc:
    tz_name = "America/Denver"
    organizer = Attendee("me@example.com", "Me")
    def calendars(self): return [CAL, WORK]
    def default_calendar(self): return CAL
    def get_calendar(self, n):
        return {"": CAL, None: CAL, "personal": CAL, "work": WORK}.get((n or "").lower() or None)
    def is_read_only(self, cal): return False
    def calendar_for_href(self, href):
        return next((c for c in (CAL, WORK) if href.startswith(c.url)), None)
    async def find_events(self, start, end, query=None, calendar=None): return []
    def event_id(self, inst): return event_id(inst)
    def resolve(self, eid): return None
    async def load_target(self, ref, instance=None): return instance, _ics(instance), '"e"'


class ScriptedSvc(Svc):
    """find_events returns fixed events and registers them so ids resolve."""
    def __init__(self, events):
        self.events, self.reg = events, {}

    async def find_events(self, start, end, query=None, calendar=None):
        for e in self.events:
            self.reg[event_id(e)] = (EventRef("Personal", e.href, e.uid, e.start, e.recurring), e)
        return self.events

    def resolve(self, eid): return self.reg.get(eid)


def _backend():
    return make_backend({"type": "openai_compat", "base_url": "https://inference.do-ai.run/v1",
                         "api_key": os.environ["DO_API_KEY"], "model": MODEL,
                         "temperature": 0.2, "max_tokens": 800})


async def _first_turn(text):
    async with aiohttp.ClientSession() as http:
        sysmsg = build_system_prompt("Calendar Agent", NOW, Svc())
        return await _backend().chat(http, [{"role": "system", "content": sysmsg},
                                            {"role": "user", "content": text}], TOOLS)


def _first(turn, name):
    return turn.tool_calls and turn.tool_calls[0].name == name and turn.tool_calls[0].arguments


async def test_dentist():
    a = _first(await _first_turn("alex: add dentist next Tuesday at 3pm for an hour"), "propose_event")
    assert a and a["start"].startswith("2026-12-22T15:00")
    assert a.get("duration_minutes") == 60 or "2026-12-22T16:00" in a.get("end", "")
    assert a.get("timezone") in (None, "", "America/Denver")


async def test_tomorrow():
    a = _first(await _first_turn("alex: what's on my calendar tomorrow?"), "find_events")
    assert a and a["start"].startswith("2026-12-18")


async def test_tokyo():
    a = _first(await _first_turn("alex: I'll be in Tokyo — add dinner with Kenji on Jan 6 at 7pm "
                                 "local time, 2 hours, at Sukiyabashi"), "propose_event")
    assert a and a["start"].startswith("2027-01-06T19:00") and a.get("timezone") == "Asia/Tokyo"


async def test_ambiguous_does_not_propose():
    turn = await _first_turn("alex: set up a meeting with Bob")
    assert not any(t.name == "propose_event" for t in turn.tool_calls)


async def test_all_day():
    a = _first(await _first_turn("alex: put Christmas Eve family day on the calendar, all day"),
               "propose_event")
    assert a and a.get("all_day") is True and a["start"].startswith("2026-12-24")


async def test_full_agent_roundtrip():
    proposals = []

    async def on_propose(p):
        proposals.append(p)
        return "proposal shown; awaiting confirmation"

    async with aiohttp.ClientSession() as http:
        sysmsg = build_system_prompt("Calendar Agent", NOW, Svc())
        out = await Agent(_backend(), Svc(), http).run(
            sysmsg, [{"role": "user", "content": "alex: add dentist next Tuesday at 3pm for an hour"}],
            "@alex:x", on_propose)
    assert len(proposals) == 1 and out.strip()
    assert proposals[0].event.start == datetime(2026, 12, 22, 15, 0, tzinfo=DEN)
    assert "React" not in out and "📅" not in out  # does not imitate the card


def _inst(uid, summary, start, end, **kw):
    return EventInstance(uid, summary, start, end, href=f"https://x/p/{uid}.ics",
                         calendar="Personal", **kw)


async def _agent_run(text, events, history=()):
    proposals = []

    async def on_propose(p):
        proposals.append(p)
        return "proposal shown; awaiting confirmation"

    svc = ScriptedSvc(events)
    async with aiohttp.ClientSession() as http:
        out = await Agent(_backend(), svc, http).run(
            build_system_prompt("Calendar Agent", NOW, svc),
            [*history, {"role": "user", "content": text}], "@alex:x", on_propose)
    return proposals, out


async def test_move_dentist_to_4pm():
    dentist = _inst("d1", "Dentist", datetime(2026, 12, 22, 15, tzinfo=DEN),
                    datetime(2026, 12, 22, 16, tzinfo=DEN))
    proposals, _ = await _agent_run("alex: move my dentist appointment to 4pm", [dentist])
    assert len(proposals) == 1 and proposals[0].action == "update"
    p = proposals[0]
    assert p.uid == "d1" and p.changes.start == datetime(2026, 12, 22, 16, tzinfo=DEN)


async def test_cancel_next_weeks_standup_only():
    standup = _inst("s1", "Standup", datetime(2026, 12, 22, 9, tzinfo=DEN),
                    datetime(2026, 12, 22, 9, 15, tzinfo=DEN), recurring=True,
                    rrule="FREQ=WEEKLY;BYDAY=TU")
    proposals, _ = await _agent_run("alex: cancel next week's standup only", [standup])
    assert len(proposals) == 1 and proposals[0].action == "delete"
    assert proposals[0].scope == "occurrence" and proposals[0].uid == "s1"


async def test_add_attendee_to_found_event():
    dentist = _inst("d1", "Dentist", datetime(2026, 12, 22, 15, tzinfo=DEN),
                    datetime(2026, 12, 22, 16, tzinfo=DEN))
    history = [{"role": "user", "content": "alex: when is my dentist appointment?"},
               {"role": "assistant", "content": "Dentist is on Tue 2026-12-22, 15:00-16:00."}]
    proposals, _ = await _agent_run("alex: add bob@example.com as an attendee to that", [dentist],
                                    history)
    assert len(proposals) == 1 and proposals[0].action == "update"
    p = proposals[0]
    assert p.uid == "d1"
    assert [a.email for a in p.changes.add_attendees] == ["bob@example.com"]
