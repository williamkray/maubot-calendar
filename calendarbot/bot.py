"""Calendar Agent maubot plugin: Matrix event handling, auth, confirmation flow, commands."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, Type

from maubot import MessageEvent, Plugin
from maubot.handlers import command, event
from mautrix.api import Method, Path
from mautrix.errors import MatrixRequestError, MNotFound
from mautrix.types import (EncryptedEvent, Event, EventID, EventType, Format, MessageType,
                           ReactionEvent, RedactionEvent, RelationType, RoomID,
                           TextMessageEventContent, UserID)
from mautrix.util import markdown
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper

from . import agent as agent_mod
from .caldav import CalDAVClient, CalDAVError
from .cards import mention_regex, normalize_reaction, parse_yes_no, render_card, render_card_final
from .llm import LLMError, ToolsUnsupportedError, make_backend
from .models import Proposal
from .service import CalDAVCalendarService, calendar_slug

MARK = "org.jobmachine.calendaragent"
PROPOSAL_MARK = "org.jobmachine.calendaragent.proposal"

CONFIG_KEYS = ["name", "allowed_users", "min_power_level", "reply_in_thread", "max_words",
               "max_context_messages", "max_tool_rounds", "proposal_ttl_minutes",
               "default_backend", "backends", "caldav", "timezone", "system_prompt_extra"]

NOT_READY = "I'm not configured yet or still starting up. Please try again in a moment."
MAX_REFUSED = 1000
REFUSAL = "Sorry, you're not allowed to use this bot."
EXPIRED = "⌛ Expired. Ask me again if you still want it."


class Config(BaseProxyConfig):
    def do_update(self, helper: ConfigUpdateHelper) -> None:
        for key in CONFIG_KEYS:
            helper.copy(key)  # `backends` and `caldav` are dicts: copied whole


@dataclass
class Pending:
    proposal: Proposal
    room_id: RoomID
    thread_root: Optional[EventID]
    card_event_id: EventID
    created_at: float = field(default_factory=time.time)


class CalendarBot(Plugin):
    name: str
    service: Optional[CalDAVCalendarService] = None

    @classmethod
    def get_config_class(cls) -> Type[BaseProxyConfig]:
        return Config

    async def start(self) -> None:
        # Initialise state before any await: events can arrive while start() is suspended.
        self.pending: dict[EventID, Pending] = {}
        self.refused: set[tuple[RoomID, Optional[EventID]]] = set()
        self.backend = None
        self.backend_error = ""
        self.service = None
        self._name_re = None
        await super().start()
        self.config.load_and_update()
        await self._setup()
        self.log.info("Calendar Agent started as %r", self.name)

    async def on_external_config_update(self) -> None:
        self.config.load_and_update()
        await self._setup()
        self.log.info("Calendar Agent configuration reloaded")

    async def _setup(self) -> None:
        """(Re)build the bot name, LLM backend and CalDAV service from self.config."""
        self.name = self.config["name"] or \
            await self.client.get_displayname(self.client.mxid) or \
            self.client.parse_user_id(self.client.mxid)[0]
        self._name_re = mention_regex(self.name)

        backend, self.backend_error = None, ""
        try:
            backend = make_backend(self.config["backends"][self.config["default_backend"]])
        except Exception as e:
            self.backend_error = f"{type(e).__name__}: {e}"
            self.log.error("Could not set up LLM backend: %s", self.backend_error)
        self.backend = backend

        cd = self.config["caldav"] or {}
        client = CalDAVClient(self.http, cd.get("url", ""), cd.get("username", ""),
                              cd.get("password", ""), log=self.log)
        service = CalDAVCalendarService(client, cd.get("default_calendar", "") or "",
                                        self.config["timezone"] or "", self.log)
        try:
            await service.refresh()
        except Exception as e:
            self.log.error("CalDAV discovery failed at setup (will retry lazily): %s", e)
        self.service = service

    @property
    def _thread_flag(self) -> Optional[bool]:
        """in_thread value for respond(): True to force a thread, None to follow the
        incoming event (never False, which would pull replies out of an existing thread)."""
        return True if self.config["reply_in_thread"] else None

    async def _cmd(self, evt: MessageEvent, content) -> EventID:
        return await self._say(evt, content, thread=False)

    async def _say(self, evt: MessageEvent, content, thread: bool = True) -> EventID:
        """Respond without ever pinging anyone (empty m.mentions)."""
        return await evt.respond(content, in_thread=self._thread_flag if thread else None,
                                 extra_content={"m.mentions": {}})

    # ------------------------------------------------------------------ auth

    def _user_allowed(self, mxid: str) -> bool:
        """allowed_users entries are regexes matched with re.fullmatch (the whole MXID must
        match; no implicit prefix matching). Empty list grants nobody via this rule."""
        for pattern in self.config["allowed_users"] or []:
            try:
                if re.fullmatch(pattern, mxid):
                    return True
            except re.error:
                self.log.warning("invalid allowed_users regex %r", pattern)
        return False

    async def is_authorized(self, room_id: RoomID, mxid: UserID) -> bool:
        if self._user_allowed(mxid):
            return True
        min_pl = self.config["min_power_level"]
        if min_pl is None or min_pl is False or \
                str(min_pl).strip().lower() in ("", "off", "none", "disabled", "false"):
            return False  # power-level rule disabled: allowed_users only
        try:
            pl = await self.client.get_state_event(room_id, EventType.ROOM_POWER_LEVELS)
            try:  # room v12: creators have infinite power, which only the create event tells us
                create = await self.client.get_state_event(room_id, EventType.ROOM_CREATE,
                                                           format="event")
                level = pl.get_user_level(mxid, create)
            except Exception as e:
                self.log.debug("create event lookup failed in %s: %s", room_id, e)
                level = pl.get_user_level(mxid)
            return level >= int(min_pl)
        except Exception as e:
            self.log.debug("power level lookup failed in %s: %s", room_id, e)
            return False

    # ------------------------------------------------------------------ should_respond

    @staticmethod
    def _body(evt) -> str:
        return getattr(evt.content, "body", None) or ""

    @staticmethod
    def _is_edit(evt) -> bool:
        rel = evt.content.relates_to
        return bool(rel and getattr(rel, "rel_type", None) == RelationType.REPLACE)

    async def should_respond(self, evt: MessageEvent) -> bool:
        if (evt.sender == self.client.mxid
                or self._body(evt).startswith("!")
                or getattr(evt.content, "msgtype", None) != MessageType.TEXT
                or self._is_edit(evt)):
            return False
        if self._name_re.search(self._body(evt)):
            return True
        if self.client.mxid in (evt.content.get("m.mentions", {}) or {}).get("user_ids", []):
            return True
        try:
            if len(await self.client.get_joined_members(evt.room_id)) == 2:
                return True
        except Exception as e:
            self.log.debug("member lookup failed: %s", e)

        root_id = evt.content.get_thread_parent()
        if root_id:
            try:
                root = await self.client.get_event(evt.room_id, root_id)
                root = await self._decrypt(root) if root else None
            except (MNotFound, MatrixRequestError, AttributeError, TypeError) as e:
                self.log.debug("thread root unavailable: %s", e)
                return False
            if root:
                if root.sender == self.client.mxid:
                    return True
                if await self.should_respond(root):
                    return True
        reply_id = evt.content.get_reply_to()
        if reply_id:
            try:
                parent = await self.client.get_event(evt.room_id, reply_id)
                parent = await self._decrypt(parent) if parent else None
                if parent and parent.sender == self.client.mxid and MARK in parent.content:
                    return True
            except (MNotFound, MatrixRequestError, AttributeError, TypeError) as e:
                self.log.debug("reply parent unavailable: %s", e)
        return False

    # ------------------------------------------------------------------ context

    async def _decrypt(self, evt):
        if isinstance(evt, EncryptedEvent):
            if not self.client.crypto:
                return None
            try:
                return await self.client.crypto.decrypt_megolm_event(evt)
            except Exception as e:
                self.log.debug("could not decrypt %s: %s", evt.event_id, e)
                return None
        return evt

    async def _thread_events(self, evt: MessageEvent, root_id: EventID) -> list:
        events: dict[EventID, object] = {}
        try:
            root = await self.client.get_event(evt.room_id, root_id)
            root = await self._decrypt(root) if root else None
            if root:
                events[root.event_id] = root
        except (MNotFound, MatrixRequestError) as e:
            self.log.debug("thread root fetch failed: %s", e)
        try:
            resp = await self.client.api.request(
                Method.GET, Path.v1.rooms[evt.room_id].relations[root_id][RelationType.THREAD.value],
                query_params={"limit": str(int(self.config["max_context_messages"]))})
            for raw in resp.get("chunk", []):
                try:
                    e = Event.deserialize({"room_id": evt.room_id, **raw})
                except Exception:
                    continue
                e = await self._decrypt(e)
                if e is not None:
                    events[e.event_id] = e
        except Exception as e:
            self.log.warning("thread relations fetch failed: %s", e)
        events[evt.event_id] = evt
        return sorted(events.values(), key=lambda x: getattr(x, "timestamp", 0) or 0)

    async def _chain_events(self, evt: MessageEvent) -> list:
        """Current message plus its reply chain, oldest first."""
        out = [evt]
        cur = evt
        for _ in range(int(self.config["max_context_messages"])):
            reply_id = getattr(cur.content, "get_reply_to", lambda: None)()
            if not reply_id:
                break
            try:
                cur = await self.client.get_event(evt.room_id, reply_id)
            except (MNotFound, MatrixRequestError, AttributeError, TypeError) as e:
                self.log.debug("reply chain broke: %s", e)
                break
            cur = await self._decrypt(cur) if cur else None
            if cur is None:
                break
            out.append(cur)
        return list(reversed(out))

    async def _display(self, mxid: UserID) -> str:
        try:
            name = await self.client.get_displayname(mxid)
        except (MatrixRequestError, MNotFound):
            name = None
        return name or self.client.parse_user_id(mxid)[0]

    async def get_context(self, evt: MessageEvent) -> list[dict]:
        root_id = evt.content.get_thread_parent()
        events = await (self._thread_events(evt, root_id) if root_id else self._chain_events(evt))
        max_words = int(self.config["max_words"])
        max_msgs = int(self.config["max_context_messages"])
        out: list[dict] = []
        words = 0
        allowed: dict[str, bool] = {}  # is_authorized cache, per get_context call
        for e in reversed(events):  # newest first
            try:
                if not e.content.msgtype.is_text:
                    continue
                text = e.content.body
            except (KeyError, AttributeError):
                continue
            if not text:
                continue
            if e.sender == self.client.mxid:
                msg = {"role": "assistant", "content": text}
            else:
                if e.sender not in allowed:
                    allowed[e.sender] = await self.is_authorized(evt.room_id, e.sender)
                if not allowed[e.sender]:
                    continue  # untrusted: never feed unauthorized users' text to the model
                msg = {"role": "user", "content": f"{e.sender}: {text}"}
            words += len(text.split())
            if out and (words > max_words or len(out) >= max_msgs):
                break
            out.append(msg)
        out.reverse()
        return out

    # ------------------------------------------------------------------ sending helpers

    @staticmethod
    def _notice(plain: str, html: Optional[str] = None) -> TextMessageEventContent:
        content = TextMessageEventContent(msgtype=MessageType.NOTICE, body=plain,
                                          format=Format.HTML,
                                          formatted_body=html or markdown.render(plain))
        content[MARK] = True
        content["m.mentions"] = {}
        return content

    async def _edit_card(self, p: Pending, plain: str, html: str) -> None:
        content = TextMessageEventContent(msgtype=MessageType.NOTICE, body=plain,
                                          format=Format.HTML, formatted_body=html)
        content["m.mentions"] = {}
        content.set_edit(p.card_event_id)  # serialize() adds m.new_content (also a notice)
        try:
            await self.client.send_message(p.room_id, content)
        except Exception as e:
            self.log.warning("could not edit card %s: %s", p.card_event_id, e)

    async def _finish_card(self, p: Pending, status: str) -> None:
        plain, html = render_card_final(p.proposal, status, self.service.tz_name)
        await self._edit_card(p, plain, html)

    async def _sweep_expired(self) -> None:
        ttl = float(self.config["proposal_ttl_minutes"]) * 60
        now = time.time()
        for card_id in [k for k, v in self.pending.items() if now - v.created_at > ttl]:
            p = self.pending.pop(card_id, None)
            if p:
                await self._finish_card(p, EXPIRED)

    def _is_expired(self, p: Pending) -> bool:
        return time.time() - p.created_at > float(self.config["proposal_ttl_minutes"]) * 60

    # ------------------------------------------------------------------ messages

    @event.on(EventType.ROOM_MESSAGE)
    async def on_message(self, evt: MessageEvent) -> None:
        if evt.sender == self.client.mxid:
            return
        if self.service is None:
            if self._name_re is not None and await self.should_respond(evt) \
                    and await self.is_authorized(evt.room_id, evt.sender):
                await self._say(evt, NOT_READY)
            return
        try:
            await self._sweep_expired()
        except Exception:
            self.log.exception("pending sweep failed")

        root = evt.content.get_thread_parent() if hasattr(evt.content, "get_thread_parent") else None
        if await self._maybe_confirm_by_text(evt, root):
            return

        if not await self.should_respond(evt):
            return
        if not await self.is_authorized(evt.room_id, evt.sender):
            key = (evt.room_id, root)
            if key not in self.refused:
                if len(self.refused) > MAX_REFUSED:
                    self.refused.clear()
                self.refused.add(key)
                await self._say(evt, REFUSAL)
            return

        await evt.mark_read()
        await self.client.set_typing(evt.room_id, timeout=60000)
        try:
            reply = await self._run_agent(evt, root)
            await self._say(evt, self._notice(reply))
        except ToolsUnsupportedError as e:
            await self._say(
                evt, "This model/endpoint doesn't support tool calling, which I need to work with "
                "the calendar. Please configure a different model (see the README). "
                f"Details: {e}")
        except LLMError as e:
            await self._say(evt, f"LLM error: {e}")
        except CalDAVError as e:
            await self._say(evt, f"Calendar error: {e}")
        except Exception:
            self.log.exception("Unexpected error handling message")
            await self._say(evt, "Something went wrong handling that. Check the bot logs.")
        finally:
            try:
                await self.client.set_typing(evt.room_id, timeout=0)
            except Exception:
                pass

    async def _run_agent(self, evt: MessageEvent, root: Optional[EventID]) -> str:
        if self.backend is None:
            raise LLMError(f"backend not configured ({self.backend_error})")
        await self.service.ensure_ready()
        context = await self.get_context(evt)
        now = datetime.now(self.service.tz)
        system = agent_mod.build_system_prompt(self.name, now, self.service,
                                               self.config["system_prompt_extra"] or "")
        thread_root = (root or evt.event_id) if self.config["reply_in_thread"] else None

        async def on_propose(proposal: Proposal) -> str:
            plain, html = render_card(proposal, self.service.tz_name)
            content = self._notice(plain, html)
            content[PROPOSAL_MARK] = True
            card_id = await self._say(evt, content)
            # Register before seeding reactions: a quick 👍 must find the proposal.
            self.pending[card_id] = Pending(proposal, evt.room_id, thread_root, card_id)
            for key in ("👍", "❌"):
                try:
                    await self.client.react(evt.room_id, card_id, key)
                except Exception as e:
                    self.log.warning("could not seed reaction %s: %s", key, e)
            return ("Proposal card posted in chat; waiting for the user to react 👍 (add) or ❌ "
                    "(cancel). Do not repeat the event details at length.")

        runner = agent_mod.Agent(self.backend, self.service, self.http,
                                 max_rounds=int(self.config["max_tool_rounds"]), log=self.log)
        return await runner.run(system, context, evt.sender, on_propose)

    # ------------------------------------------------------------------ confirmation

    async def _maybe_confirm_by_text(self, evt: MessageEvent, root: Optional[EventID]) -> bool:
        if not self.pending or getattr(evt.content, "msgtype", None) != MessageType.TEXT \
                or self._is_edit(evt):
            return False
        decision = parse_yes_no(self._body(evt), self.name)
        if decision is None:
            return False
        target: Optional[Pending] = None
        reply_id = evt.content.get_reply_to()
        if reply_id and reply_id in self.pending and self.pending[reply_id].room_id == evt.room_id:
            target = self.pending[reply_id]
        elif root:
            matches = [p for p in self.pending.values()
                       if p.room_id == evt.room_id and p.thread_root == root]
            if matches:
                target = max(matches, key=lambda p: p.created_at)
        if target is None:
            return False
        if not await self.is_authorized(evt.room_id, evt.sender):
            return False  # fall through to the normal path, which refuses at most once
        await self._decide(target.card_event_id, decision, evt.sender)
        return True

    async def _decide(self, card_id: EventID, decision: str, sender: UserID) -> None:
        p = self.pending.pop(card_id, None)  # pop BEFORE any await: no double writes
        if p is None:
            return
        if decision == "cancel":
            await self._finish_card(p, "❌ Cancelled")
            return
        p.proposal.event.created_by = str(sender)
        try:
            await self.service.create(p.proposal.event, p.proposal.calendar,
                                      uid=p.proposal.uid or None)
        except Exception as e:
            self.pending[card_id] = p
            self.log.warning("creating event failed: %s", e)
            await self._finish_card(p, f"⚠️ Failed: {e} — remove and re-add 👍, react ✅, or reply 'yes' to retry")
            return
        who = await self._display(sender)
        await self._finish_card(p, f"✅ Added to {p.proposal.calendar.name} by {who}")

    @event.on(EventType.REACTION)
    async def on_reaction(self, evt: ReactionEvent) -> None:
        if evt.sender == self.client.mxid or self.service is None:
            return
        rel = evt.content.relates_to
        card_id = getattr(rel, "event_id", None)
        decision = normalize_reaction(getattr(rel, "key", None))
        if decision is None or card_id not in self.pending:
            return
        p = self.pending[card_id]
        if p.room_id != evt.room_id:
            return
        if self._is_expired(p):
            self.pending.pop(card_id, None)
            await self._finish_card(p, EXPIRED)
            return
        if not await self.is_authorized(evt.room_id, evt.sender):
            return
        await self._decide(card_id, decision, evt.sender)

    @event.on(EventType.ROOM_REDACTION)
    async def on_redaction(self, evt: RedactionEvent) -> None:
        redacted = getattr(evt, "redacts", None)
        if not redacted:  # room v11 moved `redacts` into content
            c = evt.content
            redacted = getattr(c, "redacts", None) or (
                c.get("redacts") if hasattr(c, "get") else None)
        p = self.pending.get(redacted) if redacted else None
        if p is not None and p.room_id == evt.room_id:
            self.pending.pop(redacted, None)
            self.log.debug("proposal card %s redacted; dropped proposal", redacted)

    # ------------------------------------------------------------------ commands

    async def _cmd_auth(self, evt: MessageEvent) -> bool:
        if self.service is None:
            await self._say(evt, NOT_READY, thread=False)
            return False
        if await self.is_authorized(evt.room_id, evt.sender):
            return True
        await self._say(evt, REFUSAL, thread=False)
        return False

    @command.new(name="cal", help="Calendar Agent commands", require_subcommand=False)
    async def cal(self, evt: MessageEvent) -> None:
        await self._help(evt)

    async def _help(self, evt: MessageEvent) -> None:
        if not await self._cmd_auth(evt):
            return
        await self._cmd(evt, 
            "**Calendar Agent**\n\n"
            f"Talk to me in natural language (mention \"{self.name}\", DM me, or reply in my threads) "
            "and I'll look things up or propose events for you to confirm with 👍.\n\n"
            "- `!cal calendars`: list calendars and the resolved timezone\n"
            "- `!cal refresh`: re-run calendar discovery\n"
            "- `!cal pending`: open proposals in this room\n"
            "- `!cal help`: this message")

    @cal.subcommand("help", help="Show help")
    async def cal_help(self, evt: MessageEvent) -> None:
        await self._help(evt)

    @cal.subcommand("calendars", help="List calendars")
    async def cal_calendars(self, evt: MessageEvent) -> None:
        if not await self._cmd_auth(evt):
            return
        try:
            await self.service.ensure_ready()
        except CalDAVError as e:
            await self._cmd(evt, f"Calendar error: {e}")
            return
        s = self.service
        default = s.default_calendar()
        lines = []
        for c in s.calendars():
            mark = " **(default)**" if c.url == default.url else ""
            lines.append(f"- {c.name} (`{calendar_slug(c)}`), timezone: {c.tz or 'not set'}{mark}")
        lines.append(f"\nResolved timezone: `{s.tz_name}` (source: {s.tz_source})")
        await self._cmd(evt, "\n".join(lines))

    @cal.subcommand("refresh", help="Re-run calendar discovery")
    async def cal_refresh(self, evt: MessageEvent) -> None:
        if not await self._cmd_auth(evt):
            return
        try:
            await self.service.refresh()
        except CalDAVError as e:
            await self._cmd(evt, f"Calendar error: {e}")
            return
        await self._cmd(evt, f"Found {len(self.service.calendars())} calendar(s); "
                          f"timezone `{self.service.tz_name}` (source: {self.service.tz_source}).")

    @cal.subcommand("pending", help="List open proposals in this room")
    async def cal_pending(self, evt: MessageEvent) -> None:
        if not await self._cmd_auth(evt):
            return
        mine = [p for p in self.pending.values() if p.room_id == evt.room_id]
        if not mine:
            await self._cmd(evt, "No open proposals in this room.")
            return
        now = time.time()
        lines = [f"- {p.proposal.event.title} ({p.proposal.calendar.name}), "
                 f"{int((now - p.created_at) // 60)} min old" for p in mine]
        await self._cmd(evt, "\n".join(lines))
