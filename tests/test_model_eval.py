"""Live eval of the real agent prompt/tool schemas against a DO model. Opt-in:
DO_API_KEY=... scripts/test.sh -q -m live tests/test_model_eval.py"""
import json
import os
from datetime import datetime

import aiohttp
import pytest

from calendarbot.agent import TOOLS, Agent, build_system_prompt
from calendarbot.llm import make_backend
from calendarbot.models import Calendar
from calendarbot.tz import get_tz

pytestmark = [pytest.mark.live,
              pytest.mark.skipif(not os.environ.get("DO_API_KEY"), reason="DO_API_KEY not set")]

MODEL = os.environ.get("EVAL_MODEL", "deepseek-v4-flash-0731")
DEN = get_tz("America/Denver")
NOW = datetime(2026, 12, 17, 16, 15, tzinfo=DEN)
CAL = Calendar("https://x/p/", "Personal")
WORK = Calendar("https://x/w/", "Work")


class Svc:
    tz_name = "America/Denver"
    def calendars(self): return [CAL, WORK]
    def default_calendar(self): return CAL
    def get_calendar(self, n):
        return {"": CAL, None: CAL, "personal": CAL, "work": WORK}.get((n or "").lower() or None)
    async def find_events(self, start, end, query=None, calendar=None): return []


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
