#!/bin/sh
# Run the test suite inside the upstream maubot image, so tests see exactly the
# packages production has (no icalendar/caldav/tzdata). Extra args go to pytest.
# Integration tests (marker "integration") need Radicale: docker compose -f docker-compose.test.yml up -d
set -e
cd "$(dirname "$0")/.."
ENVFWD=""
[ -n "${DO_API_KEY:-}" ] && ENVFWD="-e DO_API_KEY"
# shellcheck disable=SC2086
exec docker run --rm --network host -v "$PWD":/src:ro -w /src \
  $ENVFWD -e PYTHONDONTWRITEBYTECODE=1 -e PYTHONPATH=/opt/maubot -e RADICALE_URL="${RADICALE_URL:-http://127.0.0.1:5232}" \
  --entrypoint python3 dock.mau.dev/maubot/maubot:latest -m pytest -p no:cacheprovider "$@"
