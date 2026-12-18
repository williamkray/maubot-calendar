# Calendar Agent (`org.jobmachine.calendaragent`) — v1 spec

Status: draft for review (2026-12-17). Built from William's answers to the kickoff questions.

## 1. Goal

A maubot plugin that acts as an agent in a Matrix room. Users talk to it in
natural language ("dentist next Tuesday 3pm for an hour"). It can read a shared
CalDAV calendar, and it proposes new events that an authorized user confirms
before anything is written.

## 2. Hard constraints

- **Runs on the stock upstream image** (`dock.mau.dev/maubot/maubot:latest`), with no
  custom container and no extra pip packages. The image was checked on 2026-12-17
  (Alpine, Python 3.14). Packages we can rely on:
  - `aiohttp` 3.13: HTTP for both the LLM and CalDAV
  - `python-dateutil` 2.9: `dateutil.tz.gettz`, `dateutil.rrule`, `dateutil.parser`
  - stdlib `xml.etree.ElementTree` for WebDAV XML (`lxml` 6.1 is also present if
    needed)
  - `mautrix` 0.21, `ruamel.yaml`
  - **Not present:** `icalendar`, `caldav`, `tzdata`.
- **Timezones:** stdlib `zoneinfo` is **broken** in that image (no system tzdata and
  no `tzdata` package, so `ZoneInfo("America/Denver")` raises). Use
  `dateutil.tz.gettz()`, which falls back to dateutil's bundled zone database and
  returns normal `tzinfo` objects (verified). Do **not** use pytz (its `localize`
  footguns) or `zoneinfo`. (`../maubot-communitybot` hit this same problem and
  worked around it with hand-coded US DST tables and fixed-offset VTIMEZONEs in
  `community/helpers/event_utils.py`. Don't copy that approach here.
  `dateutil.tz` covers every IANA zone.)
- **Everything is async.** No blocking I/O on the event loop.

## 3. Architecture

```
maubot.yaml       # id: org.jobmachine.calendaragent, name: Calendar Agent
base-config.yaml
docker-compose.test.yml   # self-contained Radicale for integration tests
calendarbot/
  __init__.py     # CalendarBot(Plugin): config, Matrix event handling, auth, confirmations
  llm.py          # Backend interface + OpenAICompatBackend (tool calling)
  agent.py        # agent loop, tool schemas, tool dispatch
  caldav.py       # thin async CalDAV client (discovery, list, query, put)
  ical.py         # minimal iCalendar serialize/parse (VEVENT, VTIMEZONE)
  tz.py           # timezone resolution helpers (dateutil-based)
tests/            # pytest unit tests (pure functions: ical, tz, xml parsing)
```

### 3.1 LLM backends (`llm.py`)

The config model borrows from `brokensandals/maubot-llm` (MIT): named
backends plus a `default_backend`. That plugin has a clean backend abstraction but
**no tool calling**. I found no existing maubot plugin that does tool calling, so
that part is new.

```python
class Backend:
    async def chat(self, http, messages: list[dict], tools: list[dict]) -> AssistantTurn: ...

@dataclass
class AssistantTurn:
    content: str | None
    tool_calls: list[ToolCall]   # ToolCall(id, name, arguments: dict)
    finish_reason: str
```

- v1 ships only `type: openai_compat`, which POSTs `{base_url}/chat/completions`
  with `tools=[{"type":"function","function":{...}}]` and `tool_choice: "auto"`.
  It covers OpenAI, DigitalOcean inference, Ollama, vLLM, LiteLLM and OpenRouter.
- The internal message format **is** the OpenAI format, so a later `anthropic` or
  `gemini` adapter only translates at the edge.
- Tool-call arguments arrive as a JSON string. Parse them defensively. If the JSON
  is invalid, return the error to the model as the tool result; don't crash.
- If the endpoint rejects `tools`, or the model never emits `tool_calls` when it
  should, reply in the room with a clear "this model/endpoint doesn't support tool
  calling" message. No JSON-prompt fallback in v1.

### 3.2 Agent loop (`agent.py`)

1. Build messages:
   - A system prompt containing the bot name, the current date and time in the
     calendar TZ, the TZ name, a **table of the next 14 dates with weekdays**
     (e.g. `Thu 2026-12-17; Fri 2026-12-18; …`), the calendar list, and the
     rules ("never invent
     dates", "ask when ambiguous", "use propose_event to create; you cannot write
     directly").
   - The conversation context, gathered from the thread or reply chain the way
     maubot-chatgpt does it (word and message limits, multi-user name prefixes).
2. Call the backend. Dispatch **every** `tool_call` in the turn, in order. Models
   do emit parallel calls; GLM, for example, calls `find_events` and
   `propose_event` together. Append each tool result message, then loop.
3. Stop when the model returns plain content, or after `max_tool_rounds`
   (default 6).
4. Post the final text as `m.notice` in the thread.

Tool-call history is **not** stored in Matrix. Each new user message rebuilds
context from visible text only, which is fine for v1.

**Tools (v1):**

| tool | args | behavior |
|---|---|---|
| `list_calendars` | — | name, URL slug, TZ, whether it's the default |
| `find_events` | `start`, `end` (ISO 8601), `query?`, `calendar?` | CalDAV time-range REPORT; returns ≤ 50 events (summary, start, end, location, all_day, recurring) |
| `propose_event` | `title`, `start`, `end` **or** `duration_minutes`, `all_day?`, `timezone?` (IANA), `location?`, `description?`, `calendar?` | Validates the event and creates a **pending proposal**. The bot posts the proposal card. The tool result tells the model "proposal shown; awaiting user confirmation". |

Validation in `propose_event`:
- end must be after start. If the model passes both `end` and
  `duration_minutes` (common), `end` wins. A mismatch is logged.
- the card always shows the weekday next to the date (`Tue 2026-12-22`). That's
  the human safety net for relative-date mistakes (see §7.1).
- timezone must resolve via `gettz`
- the calendar must exist
- if `find_events` finds overlapping events, attach them to the card as a
  warning

### 3.3 Confirmation flow (the simplest version)

- The card is an `m.notice` in the thread, for example:
  `📅 Dentist — Tue 2026-12-22 15:00–16:00 (America/Denver) · Calendar: Personal`
  `React 👍 to add, ❌ to cancel.`
  The bot pre-seeds both reactions on its own card so users can tap them.
- Pending proposals live in memory: `dict[card_event_id, Proposal]`, with a TTL
  (`proposal_ttl_minutes`, default 60). They are lost on restart. That's
  acceptable for v1: the bot replies "that proposal expired, ask again".
- An `m.reaction` event on a card from an **authorized** user (§3.5) triggers:
  - 👍 → PUT the event, edit the card to "✅ Added", and drop the proposal.
  - ❌ → edit the card to "❌ Cancelled" and drop it.
- A text reply of `yes`/`no` in the thread is accepted as a fallback for clients
  where reacting is awkward. It applies to the most recent pending proposal in
  that thread.
- If the PUT fails, edit the card to show the error and keep the proposal so the
  user can retry.
- Patterns taken from `../maubot-communitybot`'s RSVP handling:
  - ignore the bot's own reactions, since it seeds the buttons
  - match reaction keys both with and without the U+FE0F variation selector
    (`{"👍", "👍️"}`)
  - on `m.room.redaction` of a card, drop its proposal

  We don't need its un-react recompute logic, because confirmation is a one-shot
  action.
- **Contract note (models.Proposal.uid):** `Proposal` carries a `uid: str`, generated once when
  the proposal is created. The bot passes it to `service.create(event, calendar, uid=...)`, so a
  retry after a failed or timed-out PUT reuses the same UID; a 412 on a supplied UID means an
  earlier attempt already wrote the event and is treated as success (no duplicates). Without a
  uid, `create` generates one and retries once on 412.
- **All-day `end` (tool contract):** the model's `end` for all-day events is the LAST day
  (inclusive); the agent adds one day so `NewEvent.end` stays exclusive.
- **No double writes:** pop the proposal from the dict *before* awaiting the PUT
  (re-insert it on failure). Two quick 👍 reactions or a 👍 plus "yes" can then
  only write once.

### 3.4 CalDAV client (`caldav.py`)

Basic auth with an app password (`aiohttp.BasicAuth`). All requests go through
`self.http` (the maubot-provided session). The XML namespaces involved are DAV:,
`urn:ietf:params:xml:ns:caldav`, and Apple's `http://apple.com/ns/ical/` for
calendar color (optional).

- **Discovery** (if the config gives a server or principal URL rather than a
  calendar URL):
  1. PROPFIND `current-user-principal`
  2. PROPFIND `calendar-home-set`
  3. PROPFIND Depth 1 on the home, keeping collections whose `resourcetype`
     contains `C:calendar` and whose `supported-calendar-component-set` includes
     VEVENT
  4. Read `displayname` and `C:calendar-timezone` for each.
- Cache the calendar list. Refresh it on startup and with `!cal refresh`.
- **Query:** REPORT `calendar-query` with `comp-filter VEVENT` + `time-range`. Ask
  for `<C:calendar-data>` without server-side `<C:expand>`, because server support
  varies. Expand RRULEs client-side with `dateutil.rrule.rrulestr` within the
  window, honoring EXDATE. RECURRENCE-ID overrides are applied best-effort.
- **Create:** `PUT {calendar_url}/{uuid4}.ics` with
  `Content-Type: text/calendar; charset=utf-8` and `If-None-Match: *`.
  Expect 201 or 204.
- Handle errors explicitly: 401 means auth, 403/404 means the wrong URL,
  412 means a UID collision (retry with a new UID).

### 3.5 Authorization

A user may talk to the bot and confirm proposals if **either** of these holds:
- their MXID matches an `allowed_users` regex (same semantics as maubot-chatgpt;
  an empty list means "nobody via this rule"), **or**
- their power level in that room is ≥ `min_power_level` (default **100**, i.e.
  room admins).

The same gate covers reads and writes in v1. Unauthorized users get a single
polite refusal per thread, not one per message.

### 3.6 Timezones (`tz.py`)

The **calendar default TZ** is resolved in this order:
1. `timezone` in the config, if set (an explicit override)
2. the calendar's `C:calendar-timezone`: parse the VTIMEZONE's `TZID` (or
   `X-LIC-LOCATION`) and accept it if `gettz` resolves it
3. `UTC`, with a startup warning in the log

SOGo support for `calendar-timezone` is **unverified**; check it with a Depth 0
PROPFIND once a SOGo calendar is available. Radicale returns it only if a client
set it.

**Per-event override:** `propose_event.timezone`. The system prompt tells the
model to set it when the user names a place or zone ("flight lands 14:00 Tokyo
time"). The card always shows the TZ, and also the time converted to the calendar
TZ when the two differ.

**Writing:**
- Timed events use `DTSTART;TZID=<iana>:YYYYMMDDTHHMMSS` with a matching
  **VTIMEZONE** in the VCALENDAR. `ical.py` builds the VTIMEZONE from dateutil
  tz data: the STANDARD/DAYLIGHT observances in effect for the event's year,
  with RRULEs derived from that year's transition dates. Zones without DST get
  a single STANDARD block.
- All-day events use `VALUE=DATE`, with an exclusive DTEND (start + 1 day per
  day of the event).

### 3.7 iCalendar (`ical.py`)

This is a minimal, hand-rolled implementation, kept small and well unit-tested:
- **Serialize:** VCALENDAR (`VERSION:2.0`, `PRODID:-//maubot-calendar//EN`), plus
  VTIMEZONE and VEVENT with these properties:
  - `UID`
  - `DTSTAMP` (UTC)
  - `DTSTART`, `DTEND`
  - `SUMMARY`, `LOCATION`, `DESCRIPTION`
  - `CREATED`
  - `X-MAUBOT-CREATED-BY:<mxid>` (who confirmed it)

  Text escaping (`\\ \; \, \n`) and CRLF line folding at 75 octets (UTF-8-safe).
- **Parse:**
  - unfold lines and split them into (name, params, value)
  - extract VEVENTs with `DTSTART`/`DTEND`/`DURATION`, `SUMMARY`, `LOCATION`,
    `RRULE`/`EXDATE`/`RECURRENCE-ID`
  - resolve TZID via `gettz`. If that fails, read the embedded VTIMEZONE's
    TZID/X-LIC-LOCATION. If that also fails, treat the time as floating in the
    calendar TZ.
  - Ignore anything else.

## 4. Configuration (`base-config.yaml` sketch)

```yaml
name: ''                     # trigger name; blank = displayname / localpart
allowed_users: []            # regexes
min_power_level: 100         # room power level that also grants access (configurable)
reply_in_thread: true
max_words: 1500
max_context_messages: 20
max_tool_rounds: 6
proposal_ttl_minutes: 60

default_backend: main
backends:
  main:
    type: openai_compat
    base_url: https://inference.do-ai.run/v1
    api_key: CHANGEME
    model: deepseek-v4-flash-0731   # see §7.1; must support tool calling
    temperature: 0.2
    max_tokens:

caldav:
  url: https://dav.example.com/   # server, principal, or calendar URL
  username: CHANGEME
  password: CHANGEME              # app password
  default_calendar: ''            # displayname or URL slug; blank = first found
timezone: ''                      # IANA override; blank = infer from calendar

system_prompt_extra: ''           # appended to the built-in system prompt
```

## 5. Commands

- `!cal` — help
- `!cal calendars` — list discovered calendars and the resolved TZ
- `!cal refresh` — re-run discovery
- `!cal pending` — list open proposals in this room

The natural-language path is the main interface. Response triggers match
maubot-chatgpt: mention, DM, thread of a bot message, or reply to the bot.

## 6. Documentation requirements (README)

- Setup: app password, CalDAV URL examples (Radicale, SOGo
  `https://host/SOGo/dav/<user>/Calendar/`), and choosing a tool-capable model.
- **Privacy caveat:** messages and any calendar contents the agent reads
  (event titles, times, locations) are sent to the configured LLM provider. Users
  who need privacy should point the bot at a self-hosted model or a provider they
  trust.
- Security: credentials sit in the maubot instance config. Anyone with a high
  enough power level in a room the bot joins can read and write the shared
  calendar, so be careful about which rooms the bot is invited to.

## 7. Testing

- **Unit (pytest; pytest is also in the image):** ical serialize/parse
  round-trips, folding and escaping, VTIMEZONE generation (DST and non-DST
  zones), RRULE expansion, WebDAV multistatus parsing from fixture XML, tz
  resolution, and agent-loop dispatch with a fake backend.
- **Integration:** a Radicale container in this repo's own
  `docker-compose.test.yml` (self-contained), using basic auth. Exercise
  discovery, PUT and REPORT against it.
- **Live:** load the `.mbp` into a development maubot instance and
  drive it from a test account in a test room. Use a
  tool-capable model on the DO endpoint.
- Before production, run a manual smoke test against SOGo: discovery,
  `calendar-timezone`, PUT, and a VTIMEZONE round-trip.

### 7.1 Model choice (benchmarked 2026-12-17 on DO serverless inference)

The harness ran inside the upstream maubot container. It used the tool schemas
above and a system prompt with the date table. Five cases × 5 runs each:
- relative date ("next Tuesday 3pm for an hour")
- "what's on tomorrow" → `find_events`
- a Tokyo-local event → `timezone: Asia/Tokyo`
- all-day
- an ambiguous request that must *not* propose

Plus a tool-result round trip.

| model | $/1M in / out | score | p50 | notes |
|---|---|---|---|---|
| **deepseek-v4-flash-0731** | 0.14 / 0.28 | **25/25** | 1.1s | **default.** Cheapest output, perfect run |
| glm-5.3-flash | 0.15 / 0.50 | 22/25* | 1.2s | *the 3 "misses" were `find_events` + `propose_event` in parallel to check conflicts, which is fine. Good alternate |
| minimax-m3.1-flash | 0.15 / 0.60 | 23/25 | 1.3s | one all-day off by one day |
| openai-gpt-oss-120b | 0.10 / 0.70 | 23/25 | 3.2s | asked about wrong weekdays (hallucinated "Tue Dec 19") |
| anthropic-claude-5.5-haiku | 0.10 / 0.50 | 20/25 | 1.7s | always asks "Dec 22 or 29?" for "next Tuesday". Defensible but chatty |
| mistral-3-14B | 0.20 / 0.20 | 20/25 | 0.9s | resolves "next Tuesday" to Dec 29 |
| gpt-5.4-nano / gpt-4o-mini | — | 8/15, 6/15 | — | 3-rep first pass only. Over-asks, or describes instead of calling tools. Not suitable |

Before the date table was added, several models got weekday arithmetic wrong.
The table fixed most of that, so keep it. Estimated cost with the default:
about 3k input + 500 output tokens per interaction ≈ **$0.0006**, roughly 1,700
interactions per dollar. Pin a dated snapshot (`-0731`) for stable behavior and
re-run the harness when changing models. Turn the harness into `tests/model_eval.py`
in the repo, opt-in and needing an API key.

## 8. Out of scope for v1 (v2 backlog, all wanted)

Edit/delete events · create recurring events · invites/attendees and ICS
attachments · reminders (VALARM) · daily agenda posts · parsing events from
pasted emails/images · VTODO · per-user calendars/credentials · native
Anthropic/Gemini adapters · persisting proposals in the DB.

## 9. Remaining open questions

Resolved (2026-12-17): plugin ID `org.jobmachine.calendaragent` / "Calendar Agent";
`min_power_level` configurable, default 100; default model `deepseek-v4-flash-0731`;
Radicale self-contained in this repo.

Still to verify during implementation: does SOGo expose `C:calendar-timezone`?
