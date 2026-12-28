#!/usr/bin/env bash
# Stops all XDNA 2 NPU, PipeWire capture, Skydive HUD, and Hotkey services.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

"${ROOT_DIR}/scripts/stop_skydive_hud.sh" || true
"${ROOT_DIR}/scripts/stop_pipewire_capture.sh" || true
"${ROOT_DIR}/scripts/npu_mode.sh" off || true

if command -v notify-send >/dev/null 2>&1; then
  notify-send -a Waypilot -i "${ROOT_DIR}/assets/waypilot-icon.png" -t 3500 "Waypilot Stopped" "All NPU, PipeWire, HUD, and Hotkey services stopped." || true
fi
