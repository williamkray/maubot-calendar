> **This project has moved.** Its home is now <https://git.mssj.me/jobmachine/maubot-calendar>. This GitHub repository is a mirror of that one; please go there for the latest code and releases.

# Calendar Agent

A [maubot](https://github.com/maubot/maubot) plugin (`org.jobmachine.calendaragent`) that puts
an LLM-powered calendar assistant in a Matrix room. It talks to your CalDAV server, answers
questions about your schedule, and proposes new, changed or deleted events. **Nothing is
written to the calendar until an authorized user confirms it.**

## What it does

```
alice:  Calendar Agent, dentist next Tuesday 3pm for an hour
bot:    📅 Dentist
        Tue 2026-12-22 15:00–16:00 (America/Denver)
        Calendar: Personal
        ⚠️ Conflicts with:
        - Team lunch (Tue 2026-12-22 14:30–15:30)
        React 👍 to add, ❌ to cancel (or reply yes/no).
alice:  (reacts 👍)
bot:    (edits the card) ... ✅ Added to Personal by alice

alice:  what's on tomorrow?
bot:    Tomorrow (Fri 2026-12-18) you have Standup at 09:30 and Pottery at 18:00.
```

- Reads events (time-range search, recurring events expanded) and proposes new ones.
- Understands per-event timezones ("flight lands 14:00 Tokyo time") and all-day events.
- The proposal card shows the weekday next to the date, the timezone, and any conflicts.
- Confirm with 👍 (also ✅ ✔ 👌) or reply `yes`; cancel with ❌ (also 👎 🚫) or reply `no`.
- After a confirmed change is applied, the bot posts a short follow-up message (a card edit alone is easy to miss).
- Edits, deletes, recurring events and reminders (below), plus an optional daily agenda post.
- Attendees and invitations (below).

The bot responds when mentioned by name, in DMs, in threads it started or that started with a
message addressed to it, and to replies to its own messages.

## Editing, deleting, recurring events and reminders

Every change goes through the same confirmation card (👍 / ❌ / `yes` / `no`).

**Edit or delete** an existing event by describing it; the bot looks it up first.

```
alice:  move my dentist appointment to 4pm
bot:    ✏️ Edit: Dentist
        🕒 Tue 2026-12-22 15:00–16:00 (America/Denver) → Tue 2026-12-22 16:00–17:00 (America/Denver)
        React 👍 to confirm, ❌ to cancel (or reply yes/no).

alice:  cancel the dentist on Tuesday
bot:    🗑 Delete: Dentist ...
```

- Phrases that work: "rename the standup to Team sync", "change the location of Friday's lunch
  to Luigi's", "make the offsite an all-day event", "move my 3pm to Tokyo time".
- **Recurring events:** edits apply to the **entire series** (the card says so). When deleting,
  the bot asks whether you mean one occurrence or the whole series, e.g. "cancel next week's
  standup only" deletes just that occurrence (it is excluded; the rest of the series is kept).
  For a recurring event you can change the time of day, duration, title, location and notes
  for the whole series (the series keeps its start date, so past occurrences stay put and
  excluded or individually changed occurrences move with the new time).
- **What the bot refuses to edit** (it tells you and leaves the event alone; do these in your
  calendar app):
  - moving a recurring series to a different day, changing its timezone, switching it between
    all-day and timed, or changing the dates of an all-day series (deleting it is fine);
  - an occurrence that was individually changed in your calendar (you can still delete that
    occurrence);
  - events whose timezone it can't interpret (for example a Windows-style name such as
    "Mountain Standard Time"); deleting the whole series is still allowed.
  - an event that changed since the bot last looked it up (it searches again).
- **Meetings with attendees** can be edited or deleted, but the card warns that your calendar
  server (SOGo, for example) may email the attendees about the change.
- If the event changed on the server between the proposal and your confirmation, the card says
  "This event changed since I proposed this; ask me again." and nothing is written.

**Recurring and reminders when creating:**

```
alice:  standup every Tuesday and Thursday at 9:30 for 15 minutes until the end of March
alice:  rent due on the 1st of every month, all day, remind me 1 day before
alice:  dentist Tuesday 3pm, remind me 30 minutes and 1 hour before
```

Supported repeats: daily, weekly (on given weekdays), monthly (on given days of the month) and
yearly, with an interval ("every 2 weeks") and either a count or an end date. Up to 3 reminders
per event (0 minutes to 4 weeks before); they are written as display alarms (VALARM).

**Changing reminders on an existing event** works too ("remind me 1 hour before instead", "remove the
reminders"). The new list replaces all existing reminders, and the card shows the new and old ones. Alarms
set in other apps that can't be expressed as "N minutes before the start" (absolute or after-start
triggers) are replaced as well, and the card warns about them. For repeating events it applies to the whole
series, including individually changed occurrences.

## Attendees and invitations

Ask the bot to invite people by typing their email address in the chat:

```
alice:  lunch with bob@example.com on Friday at noon
alice:  add carol@example.com as an attendee to that
alice:  take bob@example.com off the planning meeting
```

- Attendees are written as `ATTENDEE` lines (and you as `ORGANIZER`); **your calendar server
  sends the invitation emails** (SOGo, for example, via implicit scheduling). The bot never sends
  mail itself, and the card says "Your calendar server will email invitations to: ..." (or
  "cancellations to: ..." when removing people). Servers that don't do scheduling just store
  the attendees.
- **Organizer:** the bot reads your address from the CalDAV server (`calendar-user-address-set`).
  If your server doesn't provide it, set `organizer_email` (and optionally `organizer_name`) in
  the config. Without an organizer address the bot refuses to invite anyone and tells you so.
- **Injection guard:** an address can only be added if it appears in a message typed in the
  current conversation by an authorized user. Addresses that appear only in event titles,
  descriptions or other search results are refused, so a malicious invite cannot make the bot
  email arbitrary people. Removal is not guarded. At most 20 attendees per event (counted after
  removals). Quoted reply text (`> ...` fallback lines) does not count as typed. Pasted text from
  an authorized user counts as typed, and so do messages from bots that have enough power level
  to count as authorized users.
- **Meetings organized by someone else:** the bot only changes attendees of events you organize
  (or that have no organizer); otherwise it tells you to ask the organizer. It never removes the
  `ORGANIZER` line, so the server can still send cancellations.
- **Organizer check:** the bot always asks the server for your addresses. If `organizer_email`
  isn't among them it logs a warning, and the card says "organizer address not confirmed by the
  server" because invitations may not be sent.
- Adding or removing attendees on a recurring event applies to the whole series (and to any
  individually changed occurrences). Other attendees' replies (accepted/declined) are kept.
- **Privacy:** attendee addresses are shown in the confirmation card, which everyone in the room
  can read, and the addresses you type are sent to the LLM provider like the rest of the
  conversation. Don't invite people from a room where their addresses shouldn't be visible.

## Daily agenda

The bot can post today's or tomorrow's events (all calendars) as a notice to chosen rooms, at one
or more times a day:

```yaml
daily_agenda:
  enabled: true
  rooms: ['!abc123:example.org']      # rooms the bot has joined
  include_empty: true                 # also post "Nothing scheduled."
  schedules:                          # time is in the calendar timezone
  - time: "07:00"
    day: today
  - time: "20:00"
    day: tomorrow                     # posted the evening before
    # rooms / include_empty here override the values above for this entry
```

Configs from before v0.4.1 with a single `time: "07:30"` keep working (as a `today` schedule).

It is plain code and **never sends anything to the LLM provider**. It is posted once per day per
room and schedule, only within 30 minutes after its `time` (a bot that was down longer skips that day), and never
pings anyone. Config changes apply without a restart. `!cal agenda [today|tomorrow]` posts the
same agenda on demand in the current room.

## Install

Requires a stock maubot (the plugin uses only what the upstream image ships).

```sh
scripts/build.sh        # creates org.jobmachine.calendaragent-v<version>.mbp
```

Upload the `.mbp` in the maubot admin UI (Plugins), create an instance bound to a bot client,
then edit the instance config (below) and invite the bot to a room.

## Configuration

See `base-config.yaml` for all options with comments. The essentials:

- `backends` / `default_backend`: the LLM. `type: openai_compat` works with any OpenAI-style
  `/chat/completions` endpoint (OpenAI, DigitalOcean inference, Ollama, vLLM, LiteLLM,
  OpenRouter). Set `base_url`, `api_key`, `model`. **The model must support tool calling.**
- `caldav.url`, `username`, `password`: the CalDAV endpoint and an **app password**. `url` can be a
  calendar URL, a principal URL, or the server root; calendars are discovered automatically.
  `default_calendar` (displayname or URL slug) chooses where new events go; blank = first found.
  `read_only_calendars` (list of displaynames or URL slugs) are calendars the bot reads (search,
  conflicts, daily agenda) but never creates, edits or deletes events on, e.g. a work calendar managed
  elsewhere. Conflicts on a proposal card are checked across all calendars.
- `organizer_email` / `organizer_name`: your address for invitations, if the CalDAV server
  doesn't advertise it (see Attendees).
- `timezone`: IANA override. Blank = the calendar's own timezone, else UTC (warning logged).
- `allowed_users` / `min_power_level`: who may use the bot (below).
- `proposal_ttl_minutes`: unconfirmed proposals expire (default 60) and are lost on restart.

### Who may use it

A user may chat with the bot **and** confirm proposals if either holds:

1. their MXID fully matches a regex in `allowed_users` (`re.fullmatch`, so
   `'@.*:example\.org'` allows a whole homeserver; an empty list grants nobody via this rule), or
2. their power level in that room is at least `min_power_level` (default 100, room admins).
   Set `min_power_level: off` to disable this rule and rely on `allowed_users` alone.

Everyone else gets one polite refusal per thread, and their reactions are ignored.

### CalDAV URL examples

| Server | URL |
|---|---|
| Radicale | `https://host/` or `https://host/<user>/` or a calendar `https://host/<user>/<id>/` |
| SOGo | `https://host/SOGo/dav/<user>/Calendar/personal/` (or `.../Calendar/` to list all) |
| Nextcloud | `https://host/remote.php/dav/calendars/<user>/<calendar>/` (or `.../remote.php/dav/`) |

Use an app password, not your main password.

### Model choice

Benchmarked on DigitalOcean serverless inference (5 cases x 5 runs: relative dates, schedule
lookup, foreign timezone, all-day, ambiguous request that must not propose):

| model | score | notes |
|---|---|---|
| `deepseek-v4.1-flash-1214` | see note | default (replaces the retired `deepseek-v4-flash-0731`); re-run `scripts/test.sh -m live` after any model change |
| `glm-5.3-flash` | 22/25 | good alternate; its "misses" were harmless parallel tool calls |
| `minimax-m3.1-flash` | 23/25 | one all-day off-by-one |
| `openai-gpt-oss-120b` | 23/25 | hallucinated weekdays |
| `anthropic-claude-5.5-haiku` | 20/25 | over-asks about "next Tuesday" |
| `mistral-3-14B` | 20/25 | resolves "next Tuesday" a week late |
| `gpt-5.4-nano`, `gpt-4o-mini` | poor | over-ask or describe instead of calling tools |

Pin a dated snapshot for stable behavior and re-run the harness after changing models (below).
If the endpoint rejects tools, the bot says so in the room.

## Commands

- `!cal` / `!cal help`: help
- `!cal calendars`: calendars with timezones, the default, read-only ones, and the resolved timezone and its source
- `!cal refresh`: re-run discovery
- `!cal pending`: open proposals in this room, with age
- `!cal agenda [today|tomorrow]`: post the agenda for today (default) or tomorrow here

Commands require the same authorization as chatting.

## Privacy and security

- **Privacy:** messages in the conversation, and any calendar contents the agent reads (event
  titles, times, locations, descriptions, attendee addresses), are sent to the configured LLM provider. The daily
  agenda and `!cal agenda` do not involve the LLM and send nothing to it. If that is a
  concern, point the bot at a self-hosted model or a provider you trust.
- **Credentials** (CalDAV password, LLM API key) are stored in the maubot instance config.
- **Shared calendar:** anyone allowed by `allowed_users` or `min_power_level` in a room the bot has
  joined can read and write the configured calendar through it. **Room creators are always
  admins** (in room v12+ they have unlimited power), so with the power-level rule enabled, anyone
  who can get the bot into a room they created can use your calendar. On a public or federated
  homeserver, turn **autojoin off** for the bot's maubot client and invite it only to rooms you
  trust, or set `min_power_level: off` and list users in `allowed_users`.
- **Attendee injection guard:** pasted text from an authorized user counts as typed by them, and
  bots with sufficient power level count as authorized users. Anything an authorized sender can
  paste can therefore authorize an invitation address.
- Pending proposals are in memory only. A user's identity is recorded in the event as
  `X-MAUBOT-CREATED-BY`.

## Development and testing

Everything runs in the upstream maubot image so tests see exactly the production packages
(no `icalendar`, `caldav`, or `tzdata`; timezones use `dateutil.tz`).

```sh
scripts/test.sh -q                                  # unit tests, no network
docker compose -f docker-compose.test.yml up -d     # Radicale on 127.0.0.1:5232 (test/test)
scripts/test.sh -q -m integration                   # CalDAV + service tests against Radicale
DO_API_KEY=... scripts/test.sh -q -m live           # opt-in model evaluation
scripts/build.sh                                    # build the .mbp
```

Design notes are in `SPEC.md`; module contracts live in `calendarbot/models.py`.

## License

MIT, see `LICENSE`.
