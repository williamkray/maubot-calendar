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
| `list_calendars` | — | name, URL slug, TZ, whether it's the default, `read_only: true` if so (§12) |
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
  warning (across ALL calendars since v0.4, see §12.1)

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
- Card edits are easy to miss (no new event), so after a confirmed proposal is applied (or fails, non-412) the bot
  also sends one short `m.notice` follow-up (`cards.render_done`) in the card's thread, or as a
  reply to the card when there is no thread. Not sent for cancel, expiry or the stale (412) path.
  A failure to send it is logged and ignored.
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
    model: deepseek-v4.1-flash-1214   # see §7.1; must support tool calling
    temperature: 0.2
    max_tokens:

caldav:
  url: https://dav.example.com/   # server, principal, or calendar URL
  username: CHANGEME
  password: CHANGEME              # app password
  default_calendar: ''            # displayname or URL slug; blank = first found
  read_only_calendars: []         # displaynames/slugs the bot reads but never writes (§12)
timezone: ''                      # IANA override; blank = infer from calendar

system_prompt_extra: ''           # appended to the built-in system prompt
```

## 5. Commands

- `!cal` — help
- `!cal calendars` — list discovered calendars (read-only ones marked) and the resolved TZ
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
| **deepseek-v4.1-flash-1214** | n/a | re-verify | n/a | **default** since v0.4.2. The original 0731 benchmark row is retired (model removed from DO) |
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

## 10. v0.2: edit, delete, recurrence, reminders, daily agenda

Same safety model: **every write goes through a confirmation card**. Contracts:
`models.EventRef`, `EventChanges`, and the new `Proposal` fields; stubs in `ical.py`
(`rrule_from_spec`, `describe_rrule`, `update_event`, `add_exdate`), `caldav.py`
(`get`, `put_existing`, `delete`), and `agenda.py`.

### 10.1 Event handles
`find_events` results carry an `id`: the first 10 hex chars of sha1(href + "|" + occurrence
start ISO). The service keeps an LRU map id → (EventRef, EventInstance), capped at 2000. The
ids are deterministic, so the same event gets the same id across runs. An unknown id gives the
tool error "unknown event id; search again with find_events".

### 10.2 Tools
- `find_events`: each item gains `id`, plus `recurrence` (human text from describe_rrule)
  when recurring.
- `propose_event`: adds `recurrence` (an object: freq, interval, by_weekday, by_monthday,
  count, until) and `reminders_minutes` (≤ 3 ints, each 0..40320).
- `propose_update(event_id, title?, start?, end?, duration_minutes?, all_day?, timezone?,
  location?, description?)`:
  - at least one change is required
  - recurring targets are changed as a **whole series**, and the card says so
  - for a recurring event, the model passes the new start/end of the listed occurrence; only
    the time of day and duration may change (see 10.6)
  - the same length limits and inclusive all-day end apply as for `propose_event`
- `propose_delete(event_id, scope?)`:
  - for recurring events `scope` is required ("occurrence" | "series"); without it, return
    an error asking the model to clarify
  - for non-recurring events scope is ignored
- At proposal time the service fetches the resource (`caldav.get`) and stores `etag` (plus
  the parsed master as `before`) on the Proposal. The 3-proposals-per-run cap covers all
  three propose tools.

### 10.3 Applying a confirmed proposal: `service.apply(proposal, confirmed_by) -> str`
- **create:** as before; NewEvent carries rrule/reminders.
- **update:** `get` the resource again; if the ETag differs from `proposal.etag`, raise
  CalDAVError(412). Then `ical.update_event` and `put_existing(href, ics, proposal.etag)`.
- **update, recurring series:** intra-day only (10.6). The master's DTSTART moves by
  `EventChanges.shift` (wall clock, date never changes) and DTEND = DTSTART + `duration`;
  EXDATE values and the RECURRENCE-ID of overrides shift by the same delta (a date-time UNTIL
  moves too), so excluded/overridden occurrences stay so. `update_event` verifies the set of
  occurrence days is unchanged and raises ValueError otherwise.
- **delete series:** `delete(href, etag)`.
- **delete occurrence:** `get`, then `ical.add_exdate`, then `put_existing`.
- **ETag check:** `apply` re-GETs for update, delete-occurrence and (when the ETag is weak or
  missing) delete-series. A strong ETag is compared as-is; with a weak/missing one the ETag
  strings are compared if both exist, else sha256 of the body against `Proposal.ics_hash`
  (captured at proposal time). A mismatch is CalDAVError(412).
- **412 at any step:** the card says "⚠️ This event changed since I proposed this; ask me
  again." and the proposal is dropped (no retry).
- `X-MAUBOT-CREATED-BY` is written only on create. Edits don't touch it.

### 10.4 Cards
- **create:** adds a `🔁 every …` line (describe_rrule) and `⏰ 30 min before` lines.
- **update:** title line `✏️ Edit: <old title>`, then the changed fields only, as
  `old → new` (times rendered as in §3.3), plus "(entire series)" for recurring.
- **delete:** `🗑 Delete: <title>` plus its time, and for recurring either "only Tue
  2026-12-22" or "entire series (every …)".
- **description:** an update shows the full new description; create cards clip at 300 chars with
  "… (+N more chars)".
- **no card imitation:** the system prompt and the on_propose tool note tell the model to answer
  with ONE short sentence pointing to the card and never reproduce the card format. A 👍/❌ on a
  non-card bot message in a thread with exactly one pending proposal gets a nudge ("Please react
  on the proposal card above."), never a confirmation.
- **final status lines:** "✅ Added/Updated/Deleted … by <name>".

### 10.6 Edit limits (data safety)
Production servers (SOGo) hold real calendars, so when in doubt an edit is refused with a tool
error rather than risking a wrong write.
- **D1 recurring series, intra-day only.** `propose_update` on a recurring target computes the
  wall-clock `shift` (new start minus the listed occurrence, in the event's zone) and a new
  `duration`; `EventChanges.start/end` are never set for recurring targets. Refused: a new start
  on a different calendar date ("Moving a recurring series to a different day isn't
  supported..."), a timezone change, an all-day <-> timed switch, any date/time change to an
  all-day series. `ical.update_event` refuses absolute start/end/tzid/all_day changes on a
  recurring master (ValueError), and RDATE series can't change time of day. The card shows
  "09:00–09:30 → 09:30–10:15 (entire series, every …)".
- **D1b shift refusals.** `ical.update_event` refuses a time shift (ValueError, surfaced as a tool
  error by a dry run in `propose_update`) when the DTSTART is floating but an EXDATE/override
  RECURRENCE-ID is zoned or UTC, or when any override has RECURRENCE-ID;RANGE=THISANDFUTURE.
  An RRULE UNTIL moves only if it equals/follows the old start time of day and precedes the new one.
- **D2 unresolvable TZID.** If a TZID of the master (DTSTART/DTEND/EXDATE/RDATE, or an
  override's RECURRENCE-ID) can't be resolved by `tz.get_tz` or an embedded VTIMEZONE's
  X-LIC-LOCATION (`ical.master_tz_status`), update and delete-occurrence are refused ("This
  event uses a timezone I can't interpret ('<TZID>'), so I won't edit it..."). Deleting the whole
  series is allowed. `update_event`/`add_exdate` raise ValueError instead of falling back to UTC.
- **D3 overridden occurrences.** `EventInstance.recurrence_id` is the RECURRENCE-ID for an
  override instance (`override=True`) and the instance's own start otherwise; it is the
  `EventRef.occurrence` and part of the event id hash. Updating an override instance is refused
  ("That occurrence was individually changed..."); deleting it adds an EXDATE at the original
  slot and removes the override.
- **D4 attendees.** Update and delete of meetings (master or override has an ATTENDEE) are
  allowed, but the card warns "👥 Meeting with attendees: your calendar server may email them
  about this" (`Proposal.has_attendees`), since servers like SOGo may send iTIP
  updates/cancellations. The human confirmation is the review step.
- **D5 fresh snapshot.** `service.load_target` always parses the snapshot from the freshly
  fetched ics (the instance filling `ref.occurrence`). If the registry instance's summary/start/
  end differ, it raises `StaleEventError` and the tool error says "That event changed since I
  last looked; let me search again" (call find_events). Card "before" values come from the
  fresh parse.
- **Proposal cap** counts only successful proposals.

### 10.7 Reminders on edit (v0.3.1)
- `EventChanges.reminders: Optional[list[int]]` (minutes before start). `None` = unchanged; a list
  REPLACES every VALARM; `[]` removes them all. `is_empty()` counts `[]` as a change.
- `EventInstance.reminders` (sorted, deduped minutes) and `other_alarms` (count) come from the
  VEVENT's own VALARMs. A TRIGGER counts as minutes-before-start only if it is a relative duration
  with RELATED absent or START and is <= 0 (`-PT15M` -> 15, `PT0M`/`-PT0S` -> 0; W/D/H/M/S
  supported, rounded to whole minutes). Absolute (VALUE=DATE-TIME), RELATED=END, positive and
  unparseable/overflowing triggers, non-DISPLAY alarms (EMAIL/AUDIO) and alarms more than 40320
  min ahead count in `other_alarms` (so a replace never silently rewrites them; the card warns).
  Each occurrence carries its source VEVENT's values. An unterminated VALARM makes a reminder edit
  refuse (ValueError) rather than drop the event properties it swallowed.
- `ical.update_event` removes every VALARM of the master and of every override of the UID, then
  appends DISPLAY alarms in build_event's format (DESCRIPTION = that VEVENT's SUMMARY after the
  update). Other lines are untouched; overrides whose alarms change get SEQUENCE/DTSTAMP bumped.
  Works for recurring series (no time shift involved, so the 10.6 shift refusals don't apply).
- `propose_update.reminders_minutes` (<= 3 ints, 0..40320; omit = unchanged). `find_events` items show
  `reminders` when non-empty and `other_alarms` when > 0, so the model can keep existing ones.
  If the given set equals the current one (and there are no other alarms) it is dropped as a
  non-change, so models that fill optional arrays with `[]` can't force a no-op write.
- Card: `⏰ Reminders: <list>` or `⏰ Reminders: none`, with ` (was: ...)` when the event had some;
  `⚠️ N other alarm(s) set elsewhere will be replaced` when `before.other_alarms > 0`.

### 10.5 Daily agenda
Config:
```yaml
daily_agenda:
  enabled: false
  rooms: []            # room IDs the bot is in
  include_empty: true
  schedules:           # v0.4.1; each: time (HH:MM, calendar tz), day (today|tomorrow)
  - time: "07:30"
    day: today         # optional per-entry `rooms` / `include_empty` override the above
```
- A background task (started in start(), cancelled in stop()) checks every 60 s using
  `agenda.is_due`. For each schedule it posts `render_agenda` for its target day across all
  calendars as an m.notice with empty m.mentions. Target = local date (`today`) or local date + 1
  (`tomorrow`); each distinct target day is fetched once per tick.
- `agenda.parse_schedules(cfg) -> (list[Schedule], warnings)` runs every tick (hot reload).
  `day` is case-insensitive, default `today`. Invalid entries (non-dict, bad time, unknown day,
  non-list rooms) are skipped with a warning (logged once via `_warn_once`, key `sched:<msg>`).
  Identical (time, day) entries are deduped; at most 8 are kept (warning).
- **Back-compat:** if `schedules` is missing, null or empty and the old `time` key is present, it
  behaves as `[{time: <time>, day: today}]`. If both are present, `schedules` wins.
- **Due keys:** `agenda_last_posted` is in memory, keyed `"HH:MM|day|room"`, valued with the local
  posting date (what `is_due` compares), with a 30-minute grace window so a restart doesn't post
  late. A today and a tomorrow schedule at different times each post once per day.
- **History rule** (`_agenda_already_posted`, used after a restart when no state exists): the
  bot's recent message counts only if its body starts with `📅 Agenda for <target day>` or
  `📅 Agenda for tomorrow, <target day>` AND it was sent on the current local date. Without the
  date check the 20:00 "tomorrow" post on D would suppress the 07:30 "today" post on D+1.
- Header: today's is `📅 Agenda for Thu 2026-12-17`; tomorrow's (schedules and
  `!cal agenda tomorrow`) is `📅 Agenda for tomorrow, Fri 2026-12-18` (`render_agenda(label=)`).
- Validation: `enabled` is on only for boolean true or the strings "true"/"yes"; `rooms` must
  be a list (anything else logs one warning and the tick is skipped). Each tick calls
  `service.ensure_ready()` first and skips the tick if that fails. A per-room failure is logged
  and the others continue.
- `!cal agenda [today|tomorrow]` posts on demand in the current room (auth applies).
- No LLM is involved, so nothing is sent to the provider.

## 11. v0.3: attendees (invitations)

- `models.Attendee(email, name="")`. Further fields:
  - `NewEvent.attendees: list[Attendee]` and `NewEvent.organizer: Optional[Attendee]`
  - `EventChanges.add_attendees: Optional[list[Attendee]]` and
    `EventChanges.remove_attendees: Optional[list[str]]` (emails)
  - `EventInstance.attendees: list[str]` (emails, for find results)
- **Organizer:** config `organizer_email` / `organizer_name` override. Otherwise
  `CalDAVClient.organizer_addresses()` reads RFC 6638 `C:calendar-user-address-set` from the
  principal (percent-decoded, validated, `preferred="1"` hrefs first; failures logged at
  WARNING). Discovery runs on every refresh even when `organizer_email` is set: if the server
  returns addresses and the configured one is not among them, a WARNING says invitations may not
  be sent. `service.organizer_addresses` (lowercase set) holds every discovered address plus the
  configured one; `Agent._check_organizer` accepts any ORGANIZER in it. `service.organizer_verified` is True when discovered, or configured and matched. With no organizer known, adding attendees is a tool
  error asking the admin to set `organizer_email`.
- **iCalendar:**
  - Write `ORGANIZER;CN=..:mailto:..` and
    `ATTENDEE;CN=..;ROLE=REQ-PARTICIPANT;PARTSTAT=NEEDS-ACTION;RSVP=TRUE:mailto:..`.
  - update_event adds attendees (deduplicated case-insensitively against existing ones) and
    removes matching ones.
  - It adds ORGANIZER when the first attendee is added and none exists. It never removes
    ORGANIZER, even when the last attendee goes (SOGo may not send the cancellation if the
    ORGANIZER vanishes in the same PUT).
  - Attendee changes are refused unless every ORGANIZER on the master and its overrides
    (`ical.organizer_emails`) is absent or equals our organizer (case-insensitive, `mailto:`
    stripped, percent-decoded): "This meeting is organized by <addr>; only the organizer can
    change its attendees. Ask them, or edit it in your calendar app."
  - Other attendees' params (PARTSTAT etc.) are preserved verbatim.
- **Injection guard:** an address may be ADDED only if it appears in the text of a user message
  in the current conversation, which is already filtered to authorized senders. The match is
  case-insensitive. Anything else is a tool error. At most 20 attendees per event, counted
  after removals (existing - removed + added); emails get basic syntax validation. Removal is
  unguarded.
  - Reply fallbacks: `bot.get_context` calls `trim_reply_fallback()` on every event, including the
    incoming one and thread events (maubot only trims in `client.get_event`), and the guard
    ignores lines starting with ">" as a second layer.
  - Address matching is Unicode-aware: a match preceded or followed by a letter/digit
    ("jöhn@corp.com") is not an address, nor is one preceded by `.`, `%`, `+`, `'` or `-` that
    would start it mid-token ("jö.hn@corp.com" yields nothing, not "hn@corp.com"); surrounding
    quotes are stripped. Existing-attendee addresses on cards that do not fully match are shown as
    "(unparseable address)", and create cards show the sender from `event.organizer` when set.
  - Names are stripped of Unicode categories Cc/Cf/Zl/Zp, whitespace-collapsed, max 100 chars.
  - Pasted text from an authorized user counts as typed by them, and bots with sufficient power
    level count as authorized users. This is accepted residual risk.
- **Card:** a "👥 Attendees: …" line on create, or "👥 + added · − removed" on update, plus
  "📧 Your calendar server will email invitations to: … (sent as <organizer email>)", with
  " ⚠️ organizer address not confirmed by the server" appended when `organizer_verified` is False
  (and "cancellations to: …" for removals). Attendee changes on a meeting with other attendees add
  "Also notified: a, b, …" (max 10, then "+N more"; `Proposal.existing_attendees`). Any other
  update or delete of a meeting shows "👥 Meeting with attendees; your calendar server may
  email: a, b, …".
- The server (e.g. SOGo, via implicit scheduling) sends the emails; the bot never sends mail.

## 12. v0.4: cross-calendar conflicts, read-only calendars

### 12.1 Cross-calendar conflicts
- `propose_event` looks for conflicts across ALL calendars (`find_events(..., calendar=None)`),
  not just the target. `propose_update` does the same when the time changes; the event being
  edited is excluded from its own conflicts (by UID, so other occurrences of the same series are
  excluded too), including events on OTHER calendars that share its UID.
- Lookup is tolerant of partial failure: calendars are queried concurrently
  (`asyncio.gather(..., return_exceptions=True)`); each failing calendar is logged as a warning
  (with its name) and the others' results are kept. `find_events` raises only if every calendar
  failed, or if a specific calendar was requested and it failed.
- A card conflict line whose event is on a different calendar than the proposal's target gets
  ` (on <calendar name>)` appended (`EventInstance.calendar`). A failed lookup stays non-fatal:
  the proposal is shown without conflicts and the failure is logged.

### 12.2 `caldav.read_only_calendars`
- A list of displaynames or URL slugs (same matching as `default_calendar`, case-insensitive).
  The bot may read them (search, conflicts, agenda) but never create, edit or delete events on
  them. Missing, null, or a single string are accepted. Hot-reloaded like `default_calendar`.
- `service.is_read_only(cal) -> bool`. In `refresh`: a read-only configured default (or, with a
  blank default, a read-only first calendar) is replaced by the first writable calendar with a
  warning. If every calendar is read-only a default is still kept (for the timezone) and all
  writes are refused. Names matching no calendar are logged as warnings.
- An entry marks a calendar read-only if it equals that calendar's own name OR slug
  (case-insensitive); so an entry matching several calendars marks all of them. `is_read_only`
  checks the given calendar itself, not the first name match.
- Calendar identity for writes is the href, not the name: `service.calendar_for_href(href)`
  returns the discovered calendar whose URL is the longest same-origin path-prefix of the href
  (percent-encoding/trailing slash ignored). `agent` (`propose_update`/`propose_delete`, and
  `proposal.calendar`) and `service.apply` (update/delete) use it for the read-only check, never
  `EventRef.calendar` (a name, possibly duplicated or stale after a rename). Fail closed: if no
  calendar contains the href the agent refuses ("can't tell which calendar this event is on; try
  `!cal refresh`") and `apply` raises `CalDAVError`. For create, `proposal.calendar` is checked.
  `EventInstance.calendar_url` carries the calendar URL.
- Enforcement: `service.apply` / `create` raise `CalDAVError` ("calendar 'X' is read-only for
  this bot") when the target calendar is read-only. This is re-checked at confirm time, since
  the config may have changed after the proposal; `bot._decide` reports it like any apply error.
- Agent: `list_calendars` adds `"read_only": true`; `propose_event` refuses with "calendar 'X' is
  read-only for this bot; choose another calendar"; `propose_update`/`propose_delete` refuse with
  "event is on read-only calendar 'X'; it can't be changed from here". The system prompt says
  read-only calendars may be searched and used for conflicts but never proposed into, and its
  `Calendars:` line marks them `(read-only)`. If every calendar is read-only, `propose_event`
  says "all calendars are read-only for this bot; nothing can be created".
- Config parsing: a string is split on commas; a list keeps string items (others are skipped with
  a warning); a dict/int/bool value is ignored with a warning.
- `!cal calendars` appends " (read-only)".

## 8. Out of scope for v1 (v2 backlog, all wanted)

~~Edit/delete events · create recurring events~~ (v0.2) · ~~invites/attendees~~ (v0.3) and ICS
attachments · ~~reminders (VALARM) · daily agenda posts~~ (v0.2) · parsing events from
pasted emails/images · VTODO · per-user calendars/credentials · native
Anthropic/Gemini adapters · persisting proposals in the DB.

## 9. Remaining open questions

Resolved (2026-12-17): plugin ID `org.jobmachine.calendaragent` / "Calendar Agent";
`min_power_level` configurable, default 100; default model `deepseek-v4.1-flash-1214`;
Radicale self-contained in this repo.

Still to verify during implementation: does SOGo expose `C:calendar-timezone`?
