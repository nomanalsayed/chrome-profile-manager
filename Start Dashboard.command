#!/bin/bash
# Starts the dashboard server and opens it in your default browser.
cd "$(dirname "$0")"
URL="http://127.0.0.1:4789"

if curl -fsS --max-time 1 "$URL/api/version" >/dev/null 2>&1; then
  open "$URL"
  echo "The dashboard is already running. To restart it, close the window it was started from."
  exit 0
fi

(sleep 1 && open "$URL") &
exec python3 server.py
