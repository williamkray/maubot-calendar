"""Calendar Agent maubot plugin: Matrix event handling, auth, confirmation flow, commands."""
from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Optional, Type

from maubot import MessageEvent, Plugin
from maubot.handlers import command, event
from mautrix.api import Method, Path
from mautrix.errors import MatrixRequestError, MNotFound
from mautrix.types import (PaginationDirection, EncryptedEvent, Event, EventID, EventType, Format, MessageType,
                           ReactionEvent, RedactionEvent, RelationType, RoomID,
                           TextMessageEventContent, UserID)
from mautrix.util import markdown
from mautrix.util.config import BaseProxyConfig, ConfigUpdateHelper

from . import agenda as agenda_mod
from . import agent as agent_mod
from .caldav import CalDAVClient, CalDAVError
from .cards import (mention_regex, normalize_reaction, parse_yes_no, render_card, render_card_final,
                    render_done)
from .llm import LLMError, ToolsUnsupportedError, make_backend
from .models import Proposal
from .service import CalDAVCalendarService, calendar_slug

MARK = "org.jobmachine.calendaragent"
PROPOSAL_MARK = "org.jobmachine.calendaragent.proposal"

CONFIG_KEYS = ["name", "allowed_users", "min_power_level", "reply_in_thread", "max_words",
               "max_context_messages", "max_tool_rounds", "proposal_ttl_minutes",
               "default_backend", "backends", "caldav", "timezone", "system_prompt_extra",
               "daily_agenda", "organizer_email", "organizer_name"]

NOT_READY = "I'm not configured yet or still starting up. Please try again in a moment."
MAX_REFUSED = 1000
REFUSAL = "Sorry, you're not allowed to use this bot."
EXPIRED = "⌛ Expired. Ask me again if you still want it."
STALE = "⚠️ This event changed since I proposed this; ask me again."


def _name_list(v, log=None) -> list[str]:
    """Config value that should be a list of strings: tolerate missing/null/a single string."""
    if v is None:
        return []
    if isinstance(v, str):
        v = v.split(",")
    elif not isinstance(v, (list, tuple, set)):
        (log.warning if log else (lambda *a: None))("ignoring config value %r: expected a list of calendar names", v)
        return []
    out = []
    for x in v:
        if x is None:
            continue
        if not isinstance(x, str):
            (log.warning if log else (lambda *a: None))("ignoring non-string calendar name %r in config", x)
            continue
        if x.strip():
            out.append(x.strip())
    return out


class Config(BaseProxyConfig):
    def do_update(self, helper: ConfigUpdateHelper) -> None:
        for key in CONFIG_KEYS:
            helper.copy(key)  # `backends`, `caldav` and `daily_agenda` are dicts: copied whole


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
        self.agenda_last_posted: dict[str, date] = {}
        self._agenda_warned: set[str] = set()
        self._nudged: set[tuple[RoomID, EventID]] = set()
        self._agenda_task: Optional[asyncio.Task] = None
        await super().start()
        self.config.load_and_update()
        await self._setup()
        self._agenda_task = asyncio.create_task(self._agenda_loop())
        self.log.info("Calendar Agent started as %r", self.name)

    async def stop(self) -> None:
        task = getattr(self, "_agenda_task", None)
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                self.log.exception("agenda task ended with an error")
            self._agenda_task = None
        await super().stop()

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
                                        self.config["timezone"] or "", self.log,
                                        organizer_email=self.config["organizer_email"] or "",
                                        organizer_name=self.config["organizer_name"] or "",
                                        read_only_calendars=_name_list(cd.get("read_only_calendars"), self.log))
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
                # maubot only trims reply fallbacks in client.get_event(); the incoming event
                # and thread events keep the quoted "> <@someone> ..." lines. Trim them all.
                trim = getattr(e.content, "trim_reply_fallback", None)
                if callable(trim):
                    trim()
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

    async def _confirm_followup(self, p: Pending, render) -> None:
        """Separate, visible message after a confirmed proposal (a card edit is easy to miss).
        It is an m.notice like every bot message, so default push rules won't notify for it.
        `render` is a zero-arg callable returning (plain, html); rendering and sending are both
        inside the try, so a failure here is logged and never raises."""
        try:
            plain, html = render()
            content = self._notice(plain, html)
            if p.thread_root:
                content.set_thread_parent(p.thread_root)
            else:
                content.set_reply(p.card_event_id)
            await self.client.send_message(p.room_id, content)
        except Exception as e:
            self.log.warning("could not send confirmation follow-up for %s: %s",
                             p.card_event_id, e)

    async def _finish_card(self, p: Pending, status: str) -> None:
        plain, html = render_card_final(p.proposal, status, self.service.tz_name,
                                         self.service.organizer, self.service.organizer_verified)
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
            plain, html = render_card(proposal, self.service.tz_name, self.service.organizer,
                                     self.service.organizer_verified)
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
            return ("Proposal card posted in chat; the user confirms by reacting to the card. "
                    "Reply with ONE short sentence pointing to the card above. Never reproduce "
                    "the card's format, never use the 📅/✏️/🗑 card headers, never ask the user "
                    "to react to your own message.")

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
        prop = p.proposal
        try:
            await self.service.apply(prop, confirmed_by=str(sender))
        except CalDAVError as e:
            if e.status == 412:
                self.log.info("proposal %s dropped: %s", card_id, e)
                await self._finish_card(p, STALE)
                return
            await self._apply_failed(card_id, p, e)
            return
        except Exception as e:
            await self._apply_failed(card_id, p, e)
            return
        who = await self._display(sender)
        await self._finish_card(p, f"{self._done_status(prop)} by {who}")
        await self._confirm_followup(p, lambda: render_done(prop, self.service.tz_name))

    async def _apply_failed(self, card_id: EventID, p: Pending, e: Exception) -> None:
        self.pending[card_id] = p
        self.log.warning("applying proposal failed: %s", e)
        await self._finish_card(p, f"⚠️ Failed: {e} — remove and re-add 👍, react ✅, or reply 'yes' to retry")
        await self._confirm_followup(p, lambda: render_done(
            p.proposal, self.service.tz_name, ok=False, error=str(e)))

    @staticmethod
    def _done_status(prop: Proposal) -> str:
        if prop.action == "update":
            return "✅ Updated"
        if prop.action == "delete":
            recurring = bool(prop.target and prop.target.recurring)
            return "🗑 Deleted this occurrence" if recurring and prop.scope == "occurrence" \
                else "🗑 Deleted"
        return f"✅ Added to {prop.calendar.name}"

    @event.on(EventType.REACTION)
    async def on_reaction(self, evt: ReactionEvent) -> None:
        if evt.sender == self.client.mxid or self.service is None:
            return
        rel = evt.content.relates_to
        card_id = getattr(rel, "event_id", None)
        decision = normalize_reaction(getattr(rel, "key", None))
        if decision is None:
            return
        if card_id not in self.pending:
            await self._nudge_wrong_target(evt, card_id)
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

    async def _nudge_wrong_target(self, evt: ReactionEvent, msg_id: EventID) -> None:
        """A confirm/cancel reaction landed on a bot message that is not a proposal card. If its
        thread has exactly one pending proposal, tell the user where to react. Never confirms."""
        try:
            if not await self.is_authorized(evt.room_id, evt.sender):
                return
            key = (evt.room_id, msg_id)
            if key in self._nudged:
                return
            target = await self.client.get_event(evt.room_id, msg_id)
            if target is None or target.sender != self.client.mxid:
                return
            thread = getattr(target.content, "get_thread_parent", lambda: None)()
            if thread is None:
                return
            open_ = [p for p in self.pending.values()
                     if p.room_id == evt.room_id and p.thread_root == thread
                     and not self._is_expired(p)]
            if len(open_) != 1:
                return
            if len(self._nudged) > MAX_REFUSED:
                self._nudged.clear()
            self._nudged.add(key)
            content = TextMessageEventContent(msgtype=MessageType.NOTICE,
                                              body="Please react on the proposal card above.")
            content["m.mentions"] = {}
            content.set_thread_parent(thread)
            await self.client.send_message(evt.room_id, content)
        except Exception as e:
            self.log.debug("reaction nudge failed: %s", e)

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

    # ------------------------------------------------------------------ daily agenda

    def _warn_once(self, key: str, msg: str) -> None:
        if key not in self._agenda_warned:
            self._agenda_warned.add(key)
            self.log.warning("daily agenda: %s", msg)

    async def _post_agenda(self, room_id: RoomID, day: date, events: list, include_empty: bool,
                           label: str = "") -> bool:
        rendered = agenda_mod.render_agenda(day, events, self.service.tz, include_empty, label)
        if rendered is None:
            return False
        plain, html = rendered
        await self.client.send_message(room_id, self._notice(plain, html))
        return True

    @staticmethod
    def _truthy(v) -> bool:
        """Only the bool True, or the strings true/yes (any case), count as enabled."""
        if isinstance(v, bool):
            return v
        return isinstance(v, str) and v.strip().lower() in ("true", "yes")

    async def _agenda_tick(self) -> None:
        cfg = self.config["daily_agenda"] or {}
        if not self._truthy(cfg.get("enabled")):
            return
        service = self.service
        if service is None:
            self._warn_once("service", "calendar service not available; skipping")
            return
        self._agenda_warned.discard("service")
        schedules, warnings = agenda_mod.parse_schedules(cfg)
        keys = {f"sched:{w}" for w in warnings}
        for w in warnings:
            self._warn_once(f"sched:{w}", w)
        for k in [k for k in self._agenda_warned if k.startswith("sched:") and k not in keys]:
            self._agenda_warned.discard(k)
        if not schedules:
            return
        raw_rooms = cfg.get("rooms") or []
        if not isinstance(raw_rooms, list):
            self._warn_once("rooms", f"rooms must be a list of room IDs, got {raw_rooms!r}; "
                                     "skipping")
            return
        self._agenda_warned.discard("rooms")
        default_rooms = [str(r) for r in raw_rooms]
        default_empty = cfg.get("include_empty", True)
        default_empty = (self._truthy(default_empty) if isinstance(default_empty, str)
                         else bool(default_empty))
        try:
            await service.ensure_ready()
        except Exception as e:
            self.log.warning("daily agenda: calendar not ready, skipping this tick: %s", e)
            return
        now = datetime.now(service.tz)
        today = now.date()
        fetched: dict[date, list] = {}
        for sch in schedules:
            target = today + timedelta(days=1) if sch.day == "tomorrow" else today
            label = "tomorrow" if sch.day == "tomorrow" else ""
            rooms = sch.rooms if sch.rooms is not None else default_rooms
            include_empty = default_empty if sch.include_empty is None else sch.include_empty
            due = []
            for r in rooms:
                key = f"{sch.key}|{r}"
                if not agenda_mod.is_due(now, sch.time, self.agenda_last_posted.get(key)):
                    continue
                # After a restart inside the grace window the state is empty: check the room
                # history so a plugin reload doesn't post the same agenda twice.
                if key not in self.agenda_last_posted and await self._agenda_already_posted(
                        r, target, today, label):
                    self.agenda_last_posted[key] = today
                    continue
                due.append(r)
            if not due:
                continue
            try:
                if target not in fetched:
                    fetched[target] = await service.find_events(
                        *agenda_mod.day_window(target, service.tz))
            except Exception:
                self.log.exception("daily agenda: fetching events for %s failed", target)
                continue
            for room in due:
                try:
                    await self._post_agenda(RoomID(room), target, fetched[target], include_empty,
                                            label)
                    self.agenda_last_posted[f"{sch.key}|{room}"] = today  # also when skipped (empty)
                except Exception:
                    self.log.exception("daily agenda: posting to %s failed", room)

    async def _agenda_already_posted(self, room: str, target: date, today: date,
                                     label: str = "") -> bool:
        """True if the bot already posted the agenda for `target` in `room` on local date
        `today`. The label ("tomorrow") is accepted for symmetry; both header formats match."""
        day_s = target.strftime('%a %Y-%m-%d')
        headers = (f"📅 Agenda for {day_s}", f"📅 Agenda for tomorrow, {day_s}")
        try:
            resp = await self.client.get_messages(RoomID(room), PaginationDirection.BACKWARD,
                                                  limit=50)
        except Exception as e:
            self.log.debug("daily agenda: history check failed in %s: %s", room, e)
            return False
        for evt in resp.events:
            if evt.sender != self.client.mxid:
                continue
            # The 20:00 "tomorrow" post on D has the same header as the 07:30 post on D+1.
            ts = getattr(evt, "timestamp", None)
            if ts is None or datetime.fromtimestamp(ts / 1000, self.service.tz).date() != today:
                continue
            evt = await self._decrypt(evt)
            body = getattr(getattr(evt, "content", None), "body", None) or ""
            if body.startswith(headers):
                return True
        return False

    async def _agenda_loop(self) -> None:
        while True:
            try:
                await self._agenda_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.log.exception("daily agenda tick failed")
            await asyncio.sleep(60)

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
            "and I'll look things up, or propose adding, changing or deleting events (including "
            "repeating ones, with reminders) for you to confirm with 👍.\n\n"
            "- `!cal calendars`: list calendars and the resolved timezone\n"
            "- `!cal refresh`: re-run calendar discovery\n"
            "- `!cal pending`: open proposals in this room\n"
            "- `!cal agenda [today|tomorrow]`: post the agenda here (no LLM involved)\n"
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
            if s.is_read_only(c):
                mark += " (read-only)"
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

    @cal.subcommand("agenda", help="Post the agenda for today or tomorrow")
    @command.argument("which", required=False)
    async def cal_agenda(self, evt: MessageEvent, which: str = "") -> None:
        if not await self._cmd_auth(evt):
            return
        which = (which or "today").strip().lower()
        if which not in ("today", "tomorrow"):
            await self._cmd(evt, "Usage: `!cal agenda [today|tomorrow]`")
            return
        try:
            await self.service.ensure_ready()
            day = datetime.now(self.service.tz).date()
            if which == "tomorrow":
                day += timedelta(days=1)
            events = await self.service.find_events(*agenda_mod.day_window(day, self.service.tz))
            if not await self._post_agenda(evt.room_id, day, events, True,
                                           "tomorrow" if which == "tomorrow" else ""):
                await self._cmd(evt, "Nothing scheduled.")
        except CalDAVError as e:
            await self._cmd(evt, f"Calendar error: {e}")
