#!/usr/bin/env bash
set -euo pipefail

LOOM_BIN="${LOOM_BIN:-/home/way/.cache/lemonade/bin/loom/releases/v0.3.0}"
PROBE_PORT="${PROBE_PORT:-18199}"

echo "=== 1. Kernel Driver & Device Node ==="
echo "Kernel: $(uname -r)"
if lsmod | awk '$1 == "amdxdna" {found=1} END {exit !found}'; then
  echo "amdxdna module: LOADED"
else
  echo "amdxdna module: NOT LOADED"
fi

if [[ -e /dev/accel/accel0 ]]; then
  ls -la /dev/accel/accel0
  echo "NPU VBNV:       $(cat /sys/class/accel/accel0/device/vbnv 2>/dev/null || echo unknown)"
  echo "NPU FW Version: $(cat /sys/class/accel/accel0/device/fw_version 2>/dev/null || echo unknown)"
  echo "NPU GID:        $(stat -c %g /dev/accel/accel0)"
else
  echo "ERROR: /dev/accel/accel0 not found!"
  exit 1
fi

echo
echo "=== 2. Loom v0.3.0 Native XDNA 2 HAL ==="
if [[ -x "${LOOM_BIN}/amdf-info" ]]; then
  "${LOOM_BIN}/amdf-info" | sed -n '/xdna:\/\//,$p'
else
  echo "Loom binary not found at ${LOOM_BIN}"
fi

if [[ "${SKIP_LOOM_PROBE:-0}" != "1" && -x "${LOOM_BIN}/loom-serve" ]]; then
  LOG_FILE="$(mktemp)"
  "${LOOM_BIN}/loom-serve" --device='xdna://0?columns=8' --pool_backing=fixed --listen="127.0.0.1:${PROBE_PORT}" >"$LOG_FILE" 2>&1 &
  PID=$!
  trap 'kill "$PID" 2>/dev/null || true; rm -f "$LOG_FILE"' EXIT
  for _ in $(seq 1 20); do
    if curl -fsS "http://127.0.0.1:${PROBE_PORT}/v1/status" >/dev/null 2>&1; then
      echo "Loom xdna://0 live HAL init: OK"
      break
    fi
    sleep 0.25
  done
  kill "$PID" 2>/dev/null || true
  wait "$PID" 2>/dev/null || true
  rm -f "$LOG_FILE"
  trap - EXIT
fi

echo
echo "=== 3. Host XRT Userspace ==="
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "${ROOT_DIR}/env.sh" ]]; then
  # shellcheck disable=SC1091
  source "${ROOT_DIR}/env.sh"
elif [[ -f /opt/xilinx/xrt/setup.sh ]]; then
  # shellcheck disable=SC1091
  source /opt/xilinx/xrt/setup.sh
fi
if command -v xrt-smi >/dev/null 2>&1; then
  xrt-smi examine 2>&1 || echo "WARNING: xrt-smi examine failed (check for xrt vs xrt-plugin-amdxdna version skew)"
else
  echo "xrt-smi: NOT INSTALLED (run ./scripts/install_host_deps.sh)"
fi

echo
echo "=== 4. XDNA 2 Vision Sidecar (Podman / FlexMLRT) ==="
if command -v podman >/dev/null 2>&1; then
  echo "podman: $(podman --version)"
  podman ps --filter name=waypilot-npu-vision --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}" 2>/dev/null || true
else
  echo "podman: NOT INSTALLED (run ./scripts/install_host_deps.sh)"
fi

echo
echo "=== 5. Disk & Active Loom LLM Endpoints ==="
df -h / | tail -n 1
if curl -fsS http://127.0.0.1:8002/v1/models >/dev/null 2>&1; then
  echo "Loom GPU server (127.0.0.1:8002): ONLINE"
else
  echo "Loom GPU server (127.0.0.1:8002): OFFLINE"
fi
if curl -fsS http://127.0.0.1:13305/api/v1/models >/dev/null 2>&1; then
  echo "Lemonade server (127.0.0.1:13305): ONLINE"
else
  echo "Lemonade server (127.0.0.1:13305): OFFLINE"
fi
