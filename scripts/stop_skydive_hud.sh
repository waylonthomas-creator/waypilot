#!/usr/bin/env bash
set -euo pipefail
for unit in waypilot-overlay.service waypilot-hotkeys.service waypilot-agentd.service; do
  systemctl --user stop "$unit" 2>/dev/null || true
  systemctl --user reset-failed "$unit" 2>/dev/null || true
done
rm -f "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/waypilot-agentd.sock"
echo "Stopped waypilot-agentd.service, waypilot-hotkeys.service, and waypilot-overlay.service."
