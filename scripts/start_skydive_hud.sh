#!/usr/bin/env bash
# Starts Skydive-style controls:
#   1. waypilot-hotkeys.service : global Wayland evdev hotkeys + always-on 45s PipeWire ring buffer
#        Ctrl+Alt+Esc -> Instant Emergency Stop (<1 ms)
#        Ctrl+Alt+U   -> Resume (ARMED)
#        Ctrl+Alt+B   -> Bookmark last 45s -> repro_bundles/
#        Ctrl+Alt+N   -> Toggle NPU (Option B OmniParser <-> Option A FastFlowLM)
#   2. waypilot-overlay.service : transparent click-through GTK4 Layer-Shell HUD + click reticle
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LAYER_SO="/usr/lib/libgtk4-layer-shell.so"

"${ROOT_DIR}/scripts/stop_skydive_hud.sh" >/dev/null 2>&1 || true

echo "Starting waypilot-agentd.service (persistent warm Qwen4 + NPU daemon)..."
systemd-run --user --unit=waypilot-agentd \
  --property=Restart=on-failure --property=RestartSec=2 \
  "${ROOT_DIR}/.venv/bin/waypilot" agentd >/dev/null

echo "Starting waypilot-hotkeys.service..."
systemd-run --user --unit=waypilot-hotkeys \
  --property=Restart=on-failure --property=RestartSec=2 \
  "${ROOT_DIR}/.venv/bin/python" -m waypilot.hotkey_daemon >/dev/null

if [[ -f "${LAYER_SO}" ]]; then
  RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
  if [[ -z "${WAYLAND_DISPLAY:-}" ]]; then
    WAYLAND_DISPLAY="$(basename "$(ls -1 "${RUNTIME_DIR}"/wayland-* 2>/dev/null | grep -v '\.lock$' | head -n 1 || echo wayland-0)")"
  fi
  echo "Starting waypilot-overlay.service on ${WAYLAND_DISPLAY} (GTK4 Layer-Shell transparent click-through HUD)..."
  systemd-run --user --unit=waypilot-overlay \
  --property=Restart=on-failure --property=RestartSec=2 \
    --setenv="LD_PRELOAD=${LAYER_SO}" \
    --setenv="WAYLAND_DISPLAY=${WAYLAND_DISPLAY}" \
    --setenv="XDG_RUNTIME_DIR=${RUNTIME_DIR}" \
    /usr/bin/python3 "${ROOT_DIR}/src/waypilot/overlay_hud.py" >/dev/null
else
  echo "WARNING: ${LAYER_SO} not found; skipping overlay HUD."
fi

sleep 1.5
echo "=== Waypilot Services Status ==="
systemctl --user is-active waypilot-agentd.service waypilot-hotkeys.service waypilot-overlay.service || true
echo "Hotkeys (Toshy macOS ⌃⌥ = physical Left Ctrl + Left Win):"
echo "  Copilot key: hold to talk, tap to type"
echo "  ⌃⌥Space (Type) | Hold ⌃⌥V (Voice) | ⌃⌥Esc (E-STOP) | ⌃⌥U (Resume) | ⌃⌥B (Repro 45s) | ⌃⌥N (Toggle NPU)"
