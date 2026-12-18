#!/bin/sh
# Build the .mbp plugin archive: org.jobmachine.calendaragent-v<version>.mbp
set -e
cd "$(dirname "$0")/.."
VERSION=$(sed -n 's/^version:[[:space:]]*//p' maubot.yaml | head -1 | tr -d '"'"'"' \r')
[ -n "$VERSION" ] || { echo "could not read version from maubot.yaml" >&2; exit 1; }
OUT="org.jobmachine.calendaragent-v${VERSION}.mbp"
rm -f "$OUT"
zip -r "$OUT" maubot.yaml base-config.yaml LICENSE calendarbot -x '*/__pycache__/*' -x '*.pyc'
echo "$PWD/$OUT"
