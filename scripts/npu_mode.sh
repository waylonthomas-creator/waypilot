#!/usr/bin/env bash
# Unified NPU mode switcher for /dev/accel/accel0 (exclusive ownership).
#
# Usage:
#   ./scripts/npu_mode.sh status
#   ./scripts/npu_mode.sh option-a [minicpm-v-4.7:1b | qwen3vl-flash:4b | ...]
#   ./scripts/npu_mode.sh option-b [omniparser-icon-640 (default) | omniparser-icon-320 | yolov8n-320 | ...]
#   ./scripts/npu_mode.sh loom [path/to/npu_model/model.json]
#   ./scripts/npu_mode.sh off
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MODE="${1:-status}"
ARG="${2:-}"

case "$MODE" in
  status)
    echo "=== NPU Mode Status (/dev/accel/accel0) ==="
    if command -v podman >/dev/null 2>&1 && podman ps --filter name=waypilot-npu-vision --format '{{.Names}}' | grep -q '^waypilot-npu-vision$'; then
      echo "  Option B (waypilot-npu-vision YOLO sidecar :5555): RUNNING"
    else
      echo "  Option B (waypilot-npu-vision YOLO sidecar :5555): stopped"
    fi
    if curl -fsS http://127.0.0.1:52625/v1/models >/dev/null 2>&1; then
      MODEL="$(cat "${HOME}/.cache/flm-serve/flm.model" 2>/dev/null || echo unknown)"
      echo "  Option A (FastFlowLM VLM :52625):          RUNNING (${MODEL})"
    else
      echo "  Option A (FastFlowLM VLM :52625):          stopped"
    fi
    if curl -fsS http://127.0.0.1:8003/v1/status >/dev/null 2>&1; then
      echo "  Loom NPU (xdna://0 :8003):                 RUNNING"
    else
      echo "  Loom NPU (xdna://0 :8003):                 stopped"
    fi
    ;;
  option-a)
    "${ROOT_DIR}/scripts/start_flm_vision.sh" "${ARG:-minicpm-v-4.7:1b}"
    ;;
  option-b)
    "${ROOT_DIR}/scripts/stop_flm_vision.sh" >/dev/null 2>&1 || true
    "${ROOT_DIR}/scripts/stop_loom_npu.sh" >/dev/null 2>&1 || true
    "${ROOT_DIR}/scripts/start_xdna_vision.sh" "${ARG:-omniparser-icon-640}"
    ;;
  loom)
    "${ROOT_DIR}/scripts/stop_flm_vision.sh" >/dev/null 2>&1 || true
    "${ROOT_DIR}/scripts/stop_xdna_vision.sh" >/dev/null 2>&1 || true
    "${ROOT_DIR}/scripts/start_loom_npu.sh" "${ARG}"
    ;;
  off)
    "${ROOT_DIR}/scripts/stop_flm_vision.sh" || true
    "${ROOT_DIR}/scripts/stop_xdna_vision.sh" || true
    "${ROOT_DIR}/scripts/stop_loom_npu.sh" || true
    echo "All NPU services stopped."
    ;;
  *)
    echo "Usage: $0 {status|option-a [model]|option-b [onnx_stem]|loom [model.json]|off}"
    exit 1
    ;;
esac
