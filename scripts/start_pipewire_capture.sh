#!/usr/bin/env bash
# Starts the persistent KDE Wayland PipeWire ScreenCast -> /dev/shm frame daemon.
# On first launch, KDE displays a screen/window picker; approve it once to save a
# restore token in ~/.cache/waypilot/portal_restore_token for instant future runs.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
systemctl --user stop waypilot-pipewire.service 2>/dev/null || true
systemctl --user reset-failed waypilot-pipewire.service 2>/dev/null || true

systemd-run --user --unit=waypilot-pipewire \
  --property=Restart=on-failure --property=RestartSec=3 \
  --setenv="PW_SOURCE_TYPE=${PW_SOURCE_TYPE:-1}" \
  --setenv="PW_MAX_FPS=${PW_MAX_FPS:-30}" \
  /usr/bin/python3 "${ROOT_DIR}/src/waypilot/pipewire_capture_daemon.py" >/dev/null

echo "Started waypilot-pipewire.service."
echo "Approve the KDE ScreenCast prompt (once) to begin <3 ms /dev/shm frame streaming."
echo "Check status with: journalctl --user -u waypilot-pipewire.service -n 20 --no-pager"
