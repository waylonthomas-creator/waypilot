#!/usr/bin/env bash
set -euo pipefail
for unit in waypilot-overlay.service waypilot-hotkeys.service; do
  systemctl --user stop "$unit" 2>/dev/null || true
  systemctl --user reset-failed "$unit" 2>/dev/null || true
done
echo "Stopped waypilot-hotkeys.service and waypilot-overlay.service."
