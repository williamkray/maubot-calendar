"""bot.py behaviours that don't need a running maubot: agenda config validation, tick gating,
and the wrong-message reaction nudge (stubbed `self`)."""
import logging
from types import SimpleNamespace

import pytest

from calendarbot.bot import CalendarBot, Pending
from calendarbot.models import Proposal

pytest.importorskip("maubot")


def make_self(cfg, service):
    me = SimpleNamespace(config={"daily_agenda": cfg}, service=service, _agenda_warned=set(),
                         agenda_last_posted={}, log=logging.getLogger("t"), posted=[])
    me._warn_once = lambda key, msg: me._agenda_warned.add(key)
    me._truthy = CalendarBot._truthy
    me._post_agenda = lambda *a, **k: me.posted.append(a)
    return me


class Svc:
    def __init__(self, fail=False):
        self.fail, self.ready_calls = fail, 0

    async def ensure_ready(self):
        self.ready_calls += 1
        if self.fail:
            raise RuntimeError("down")

    tz = None


@pytest.mark.parametrize("v,want", [(True, True), ("true", True), ("Yes", True), ("false", False),
                                    ("no", False), (1, False), (None, False), ("on", False)])
def test_enabled_parsing(v, want):
    assert CalendarBot._truthy(v) is want


async def test_tick_disabled_string_does_nothing():
    svc = Svc()
    me = make_self({"enabled": "false", "rooms": ["!a:x"]}, svc)
    await CalendarBot._agenda_tick(me)
    assert svc.ready_calls == 0


async def test_tick_rooms_string_warns_and_skips():
    svc = Svc()
    me = make_self({"enabled": True, "rooms": "!a:x"}, svc)
    await CalendarBot._agenda_tick(me)
    assert "rooms" in me._agenda_warned and svc.ready_calls == 0


async def test_tick_skips_when_service_not_ready():
    svc = Svc(fail=True)
    me = make_self({"enabled": True, "rooms": ["!a:x"], "time": "00:00"}, svc)
    await CalendarBot._agenda_tick(me)  # must not raise
    assert svc.ready_calls == 1 and not me.posted


# ------------------------------------------------------------------ reaction nudge

class Rx:
    def __init__(self, sender="@u:x", room="!r:x"):
        self.sender, self.room_id = sender, room


def nudge_self(pending, msg_sender="@bot:x", thread="$root", authorized=True):
    sent = []

    async def get_event(room, eid):
        content = SimpleNamespace(get_thread_parent=lambda: thread)
        return SimpleNamespace(sender=msg_sender, content=content)

    async def send_message(room, content):
        sent.append(content)

    async def is_authorized(room, mxid):
        return authorized

    me = SimpleNamespace(
        client=SimpleNamespace(mxid="@bot:x", get_event=get_event, send_message=send_message),
        pending=pending, _nudged=set(), log=logging.getLogger("t"), sent=sent,
        is_authorized=is_authorized, _is_expired=lambda p: False)
    return me


def pend(root="$root", room="!r:x", card="$card"):
    return Pending(Proposal(event=None, calendar=None), room, root, card)


async def test_nudge_only_with_exactly_one_pending_in_thread():
    me = nudge_self({"$card": pend()})
    await CalendarBot._nudge_wrong_target(me, Rx(), "$msg")
    assert len(me.sent) == 1 and me.sent[0].body == "Please react on the proposal card above."
    assert me.sent[0]["m.mentions"] == {} and len(me.pending) == 1  # never confirms
    await CalendarBot._nudge_wrong_target(me, Rx(), "$msg")  # not repeated for the same message
    assert len(me.sent) == 1


async def test_no_nudge_when_ambiguous_foreign_or_unauthorized():
    two = {"$c1": pend(card="$c1"), "$c2": pend(card="$c2")}
    for me in (nudge_self(two), nudge_self({"$card": pend()}, msg_sender="@other:x"),
               nudge_self({"$card": pend()}, authorized=False),
               nudge_self({"$card": pend(root="$other")}), nudge_self({}), nudge_self({"$card": pend()}, thread=None)):
        await CalendarBot._nudge_wrong_target(me, Rx(), "$msg")
        assert me.sent == []
