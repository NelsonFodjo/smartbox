#!/usr/bin/env bash
# Auto-build & upload whenever src/main.cpp is saved.
# Usage: ./watch_upload.sh         (USB)
#        ./watch_upload.sh ota     (Wi-Fi OTA to smartbox-esp32.local)
set -u
cd "$(dirname "$0")"
PIO="/home/nelco/.platformio/penv/bin/pio"
ENV="esp32dev"
[ "${1:-}" = "ota" ] && ENV="esp32ota"

echo "Watching src/main.cpp -> auto-upload ($ENV). Ctrl+C to stop."
last=""
while true; do
  cur=$(stat -c %Y src/main.cpp 2>/dev/null || echo "")
  if [ -n "$cur" ] && [ "$cur" != "$last" ]; then
    last="$cur"
    echo "[$(date +%H:%M:%S)] Change detected -> building & uploading ($ENV)..."
    "$PIO" run -e "$ENV" -t upload || true
  fi
  sleep 1
done
