# Calendar Agent (maubot plugin) — dev notes

- Design source of truth: `SPEC.md`. Module contracts: `calendarbot/models.py` and the
  stub signatures/docstrings in each module. Don't change a contract without updating SPEC.md.
- Runtime = stock `dock.mau.dev/maubot/maubot:latest` (Alpine, Py 3.14). Only use packages it
  ships: aiohttp, python-dateutil, stdlib xml.etree, mautrix. NO icalendar/caldav/tzdata/zoneinfo.
  Use `dateutil.tz.gettz` (via `calendarbot.tz.get_tz`) for timezones.
- All I/O async. No blocking calls on the event loop.
- Tests: `scripts/test.sh` (runs pytest inside the maubot image). Unit tests must not need network.
  Integration: `docker compose -f docker-compose.test.yml up -d` then `scripts/test.sh -m integration`.
- Live testing notes for the maintainer's own dev stack live in `CLAUDE.local.md` (untracked).
