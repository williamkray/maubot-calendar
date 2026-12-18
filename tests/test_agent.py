import json
from datetime import date, datetime, timedelta

import pytest

from calendarbot.agent import TOOLS, Agent, build_system_prompt
from calendarbot.llm import AssistantTurn, Backend, LLMError, ToolCall
from calendarbot.models import Calendar, EventInstance
from calendarbot.tz import get_tz

DEN = get_tz("America/Denver")
NOW = datetime(2026, 12, 17, 16, 15, tzinfo=DEN)
PERSONAL = Calendar("https://x/p/", "Personal")
WORK = Calendar("https://x/w/", "Work")


class FakeService:
    tz_name = "America/Denver"

    def __init__(self, events=None, fail_find=False):
        self.events = events or []
        self.fail_find = fail_find
        self.find_calls = []

    def calendars(self):
        return [PERSONAL, WORK]

    def default_calendar(self):
        return PERSONAL

    def get_calendar(self, n):
        if not n:
            return PERSONAL
        return {"personal": PERSONAL, "work": WORK}.get(n.lower())

    async def find_events(self, start, end, query=None, calendar=None):
        self.find_calls.append((start, end, query, calendar))
        if self.fail_find:
            raise RuntimeError("caldav down")
        return self.events


class ScriptedBackend(Backend):
    def __init__(self, turns):
        super().__init__({})
        self.turns = list(turns)
        self.seen = []

    async def chat(self, http, messages, tools):
        self.seen.append(json.loads(json.dumps(messages)))
        assert tools is TOOLS
        return self.turns.pop(0)


def call_turn(*calls, content=None):
    tcs = [ToolCall(id=f"id{i}", name=n, arguments=a) for i, (n, a) in enumerate(calls)]
    raw = {"role": "assistant", "content": content, "tool_calls": [
        {"id": t.id, "type": "function",
         "function": {"name": t.name, "arguments": json.dumps(t.arguments)}} for t in tcs]}
    return AssistantTurn(content=content, tool_calls=tcs, finish_reason="tool_calls", raw_message=raw)


def text_turn(text):
    return AssistantTurn(content=text, raw_message={"role": "assistant", "content": text},
                         finish_reason="stop")


class Recorder:
    def __init__(self):
        self.proposals = []

    async def __call__(self, p):
        self.proposals.append(p)
        return "card posted"


async def run(turns, svc=None, rounds=6, convo=None):
    svc = svc or FakeService()
    be = ScriptedBackend(turns)
    rec = Recorder()
    out = await Agent(be, svc, None, max_rounds=rounds).run(
        "SYS", convo or [{"role": "user", "content": "hi"}], "@w:x", rec)
    return out, be, rec, svc


def tool_results(be, idx=-1):
    return [json.loads(m["content"]) for m in be.seen[idx] if m["role"] == "tool"]


def test_system_prompt():
    p = build_system_prompt("Calendar Agent", NOW, FakeService(), extra="Be nice.")
    assert "Calendar Agent" in p and "Thursday 2026-12-17 16:15 (America/Denver)" in p
    assert "Thu 2026-12-17; Fri 2026-12-18" in p and "Wed 2018" not in p
    assert "Wed 2026-12-30" in p and "Thu 2026-12-31" not in p
    assert '"Personal" (default)' in p and '"Work"' in p and '"Work" (default)' not in p
    assert "propose_event" in p and p.rstrip().endswith("Be nice.")


def test_tool_schema_names():
    assert [t["function"]["name"] for t in TOOLS] == ["list_calendars", "find_events", "propose_event"]


async def test_dentist():
    args = {"title": "Dentist", "start": "2026-12-22T15:00:00", "duration_minutes": 60}
    out, be, rec, svc = await run([call_turn(("propose_event", args)), text_turn("Proposed!")])
    assert out == "Proposed!"
    assert len(rec.proposals) == 1
    p = rec.proposals[0]
    assert p.requester == "@w:x" and p.calendar is PERSONAL
    assert p.event.start == datetime(2026, 12, 22, 15, 0, tzinfo=DEN)
    assert p.event.end == datetime(2026, 12, 22, 16, 0, tzinfo=DEN)
    assert p.event.tzid == "America/Denver" and not p.event.all_day
    r = tool_results(be)[0]
    assert r == {"status": "proposal_shown", "awaiting_confirmation": True,
                 "conflicts": [], "note": "card posted",
                 "shown_on_card": "Tue 2026-12-22 15:00–16:00 (America/Denver)"}
    # conflict lookup over [start, end)
    assert svc.find_calls[0][:2] == (p.event.start, p.event.end)
    # raw message appended verbatim, before the tool message
    roles = [m["role"] for m in be.seen[1]]
    assert roles == ["system", "user", "assistant", "tool"]
    assert be.seen[1][0]["content"] == "SYS"


async def test_default_duration_60():
    out, be, rec, _ = await run([call_turn(("propose_event", {"title": "X", "start": "2026-12-22T09:00"})),
                                 text_turn("ok")])
    assert rec.proposals[0].event.end - rec.proposals[0].event.start == timedelta(hours=1)


async def test_parallel_find_and_propose():
    ev = EventInstance("u", "Lunch", datetime(2026, 12, 22, 15, 30, tzinfo=DEN),
                       datetime(2026, 12, 22, 16, 30, tzinfo=DEN), calendar="Personal")
    svc = FakeService([ev])
    turns = [call_turn(
        ("find_events", {"start": "2026-12-22", "end": "2026-12-23"}),
        ("propose_event", {"title": "D", "start": "2026-12-22T15:00", "end": "2026-12-22T16:00"}),
        ("list_calendars", {})), text_turn("done")]
    out, be, rec, _ = await run(turns, svc)
    assert out == "done" and len(rec.proposals) == 1
    msgs = [m for m in be.seen[1] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in msgs] == ["id0", "id1", "id2"]
    r = [json.loads(m["content"]) for m in msgs]
    assert r[0]["count"] == 1 and r[0]["events"][0]["summary"] == "Lunch"
    assert r[0]["events"][0]["start"] == "2026-12-22T15:30:00-07:00"
    assert len(r[1]["conflicts"]) == 1 and r[1]["conflicts"][0]["summary"] == "Lunch"
    assert r[2]["calendars"] == [{"name": "Personal", "timezone": "America/Denver", "default": True},
                                 {"name": "Work", "timezone": "America/Denver", "default": False}]
    assert len(rec.proposals[0].conflicts) == 1
    # find_events date-only end is inclusive of that day: window covers 12-22..12-24
    assert svc.find_calls[0][1] == datetime(2026, 12, 24, tzinfo=DEN)


async def test_find_events_cap_50():
    evs = [EventInstance(str(i), f"e{i}", datetime(2026, 12, 18, 9, tzinfo=DEN),
                         datetime(2026, 12, 18, 10, tzinfo=DEN)) for i in range(60)]
    _, be, _, _ = await run([call_turn(("find_events", {"start": "2026-12-18", "end": "2026-12-18"})),
                             text_turn("x")], FakeService(evs))
    r = tool_results(be)[0]
    assert r["count"] == 50 and r["truncated"] is True


async def test_end_wins_over_duration(caplog):
    args = {"title": "X", "start": "2026-12-22T15:00", "end": "2026-12-22T17:00", "duration_minutes": 30}
    with caplog.at_level("WARNING"):
        _, _, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
    assert rec.proposals[0].event.end == datetime(2026, 12, 22, 17, 0, tzinfo=DEN)
    assert "disagree" in caplog.text


async def test_end_before_start_error():
    args = {"title": "X", "start": "2026-12-22T15:00", "end": "2026-12-22T14:00"}
    out, be, rec, _ = await run([call_turn(("propose_event", args)), text_turn("sorry")])
    assert rec.proposals == []
    assert "end must be after start" in tool_results(be)[0]["error"]


async def test_invalid_timezone():
    args = {"title": "X", "start": "2026-12-22T15:00", "timezone": "Mars/Olympus"}
    _, be, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
    assert rec.proposals == [] and "invalid timezone" in tool_results(be)[0]["error"]


async def test_all_day():
    args = {"title": "Family day", "start": "2026-12-24", "all_day": True}
    _, _, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
    e = rec.proposals[0].event
    assert e.all_day and e.start == date(2026, 12, 24) and e.end == date(2026, 12, 25)
    assert e.tzid is None and not isinstance(e.start, datetime)


async def test_date_only_implies_all_day_multi_day():
    args = {"title": "Trip", "start": "2026-12-24", "end": "2026-12-27"}
    _, _, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
    e = rec.proposals[0].event
    assert e.all_day and e.end == date(2026, 12, 28)  # model end is inclusive; NewEvent.end is exclusive


async def test_tokyo_override():
    args = {"title": "Dinner", "start": "2027-01-06T19:00", "duration_minutes": 120,
            "timezone": "Asia/Tokyo", "location": "Sukiyabashi"}
    _, _, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
    e = rec.proposals[0].event
    tokyo = get_tz("Asia/Tokyo")
    assert e.tzid == "Asia/Tokyo" and e.location == "Sukiyabashi"
    assert e.start == datetime(2027, 1, 6, 19, 0, tzinfo=tokyo)
    assert e.start.utcoffset() == timedelta(hours=9)
    assert e.end == datetime(2027, 1, 6, 21, 0, tzinfo=tokyo)


async def test_max_rounds():
    turns = [call_turn(("list_calendars", {})) for _ in range(3)]
    out, be, _, _ = await run(turns, rounds=3)
    assert "stuck" in out and len(be.seen) == 3


async def test_empty_content_fallback():
    out, *_ = await run([text_turn(None)])
    assert out


async def test_tool_errors_surface():
    turns = [call_turn(("propose_event", {"start": "2026-12-22T15:00"}),
                       ("propose_event", {"title": "X", "start": "soon"}),
                       ("propose_event", {"title": "X", "start": "2026-12-22T15:00", "calendar": "Nope"}),
                       ("nonexistent", {}),
                       ("find_events", {"_raw": "{bad", "_error": "invalid JSON"})),
             text_turn("fixed")]
    out, be, rec, _ = await run(turns)
    assert out == "fixed" and rec.proposals == []
    errs = [r["error"] for r in tool_results(be)]
    assert "title is required" in errs[0]
    assert "ISO 8601" in errs[1]
    assert "unknown calendar" in errs[2]
    assert "unknown tool" in errs[3]
    assert "invalid JSON" in errs[4]


async def test_conflict_lookup_failure_does_not_block():
    args = {"title": "X", "start": "2026-12-22T15:00"}
    _, be, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")],
                              FakeService(fail_find=True))
    assert len(rec.proposals) == 1 and tool_results(be)[0]["status"] == "proposal_shown"


async def test_find_events_service_exception_is_tool_error():
    _, be, _, _ = await run([call_turn(("find_events", {"start": "2026-12-22", "end": "2026-12-23"})),
                             text_turn("k")], FakeService(fail_find=True))
    assert "error" in tool_results(be)[0]


async def test_callback_once_per_proposal():
    a = {"title": "A", "start": "2026-12-22T15:00"}
    b = {"title": "B", "start": "2026-12-23T15:00"}
    _, _, rec, _ = await run([call_turn(("propose_event", a), ("propose_event", b)), text_turn("k")])
    assert [p.event.title for p in rec.proposals] == ["A", "B"]


async def test_llm_error_propagates():
    class Boom(Backend):
        async def chat(self, *a):
            raise LLMError("x")

    with pytest.raises(LLMError):
        await Agent(Boom({}), FakeService(), None).run("s", [], "@u:x", Recorder())


async def test_all_day_end_inclusive_and_invalid():
    args = {"title": "Trip", "start": "2026-12-24", "end": "2026-12-24"}
    _, _, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
    assert rec.proposals[0].event.end == date(2026, 12, 25)  # end == start is one day
    args = {"title": "Trip", "start": "2026-12-24", "end": "2026-12-23"}
    _, be, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
    assert not rec.proposals and "error" in tool_results(be)[0]


async def test_proposal_uid_set_and_unique():
    args = {"title": "A", "start": "2026-12-22T15:00"}
    _, _, rec, _ = await run([call_turn(("propose_event", args), ("propose_event", args)),
                              text_turn("k")])
    u = [p.uid for p in rec.proposals]
    assert all(x.endswith("@calendaragent") for x in u) and u[0] != u[1]


async def test_length_limits():
    for k, n in (("title", 201), ("location", 201), ("description", 2001)):
        args = {"title": "A", "start": "2026-12-22T15:00", k: "x" * n}
        _, be, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
        assert not rec.proposals and "too long" in tool_results(be)[0]["error"], k
    args = {"title": "x" * 200, "start": "2026-12-22T15:00", "location": "y" * 200,
            "description": "z" * 2000}
    _, _, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
    assert len(rec.proposals) == 1


async def test_proposal_cap_per_run():
    args = {"title": "A", "start": "2026-12-22T15:00"}
    turns = [call_turn(*[("propose_event", args)] * 5), text_turn("k")]
    _, be, rec, _ = await run(turns)
    assert len(rec.proposals) == 3
    res = tool_results(be)
    assert res[3] == res[4] == {"error": "proposal limit reached for this message"}


async def test_find_window_over_366_days_rejected():
    args = {"start": "2026-01-01", "end": "2027-12-31"}
    _, be, _, svc = await run([call_turn(("find_events", args)), text_turn("k")])
    assert "error" in tool_results(be)[0] and not svc.find_calls
    args = {"start": "2026-01-01", "end": "2026-12-31"}
    _, be, _, svc = await run([call_turn(("find_events", args)), text_turn("k")])
    assert svc.find_calls


async def test_timezone_canonicalised_and_validated():
    args = {"title": "A", "start": "2027-01-06T19:00", "timezone": "asia/tokyo"}
    _, _, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
    assert rec.proposals[0].event.tzid == "Asia/Tokyo"
    for bad in ("../Tokyo", "Asia/To kyo"):
        args = {"title": "A", "start": "2027-01-06T19:00", "timezone": bad}
        _, be, rec, _ = await run([call_turn(("propose_event", args)), text_turn("k")])
        assert not rec.proposals and "error" in tool_results(be)[0], bad


def test_system_prompt_untrusted_rules():
    p = build_system_prompt("Calendar Agent", NOW, FakeService())
    assert "untrusted" in p and "URLs" in p and "LAST day" in p
