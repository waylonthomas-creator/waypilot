#!/usr/bin/env bash
set -euo pipefail
systemctl --user stop waypilot-pipewire.service 2>/dev/null || true
systemctl --user reset-failed waypilot-pipewire.service 2>/dev/null || true
rm -f /dev/shm/waypilot-frame.json /dev/shm/waypilot-frame-0.rgb /dev/shm/waypilot-frame-1.rgb /dev/shm/waypilot-monitor.json
echo "Stopped waypilot-pipewire.service."
