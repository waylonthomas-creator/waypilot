#!/usr/bin/env bash
# Starts the full XDNA 2 NPU + PipeWire + Skydive HUD & Hotkeys stack.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -n "${1:-}" ]]; then
  MODEL="$1"
else
  MODEL="$("${ROOT_DIR}/.venv/bin/python" -c 'from waypilot.config import load_config; print(load_config().npu.option_b_model)' 2>/dev/null || echo omniparser-icon-640)"
fi

notify() {
  if command -v notify-send >/dev/null 2>&1; then
    notify-send -a Waypilot -i "${ROOT_DIR}/assets/waypilot-icon.png" -t 4000 "$1" "$2" || true
  fi
}

notify "Waypilot" "Starting NPU (${MODEL}), PipeWire, HUD & Hotkeys..."

"${ROOT_DIR}/scripts/npu_mode.sh" option-b "${MODEL}"
"${ROOT_DIR}/scripts/start_pipewire_capture.sh"
"${ROOT_DIR}/scripts/start_skydive_hud.sh"

notify "Waypilot Ready" "Option B (${MODEL}), PipeWire, HUD & Hotkeys are LIVE."
