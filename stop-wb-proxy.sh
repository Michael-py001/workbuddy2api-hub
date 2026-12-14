#!/bin/sh
# ===========================================================
#  WorkBuddy proxy - stop / quit (macOS / Linux)
#
#  Stops every wb_proxy.py instance AND every console_tail.py
#  log viewer on this machine (from any folder).
#
#  Usage: ./stop-wb-proxy.sh        (or double-click the .command)
# ===========================================================

set -u

PATTERN='python.*(wb_proxy|console_tail)\.py'

echo "Stopping WorkBuddy proxy and log viewer ..."
pkill -f "$PATTERN" 2>/dev/null || true
sleep 1
if pgrep -f "$PATTERN" >/dev/null 2>&1; then
  echo "  [WARN] some processes are still alive; they may still hold the port."
else
  echo "  all stopped."
fi
