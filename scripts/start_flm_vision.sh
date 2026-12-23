#!/usr/bin/env bash
# Starts FastFlowLM (Option A: NPU Vision-Language Model) on /dev/accel/accel0
# as a clean user systemd transient unit (`waypilot-flm.service`) using the
# matched XRT 2.28.0 + amdxdna plugin from opt/xrt/usr.
#
# Usage:
#   ./scripts/start_flm_vision.sh [model_tag]
# Default model: minicpm-v-4.7:1b
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
XRT_PREFIX="${ROOT_DIR}/opt/xrt/usr"

MODEL="${1:-${FLM_MODEL:-minicpm-v-4.7:1b}}"
PORT="${FLM_PORT:-52625}"
PMODE="${FLM_PMODE:-performance}"
CTX_LEN="${FLM_CTX_LEN:-8192}"
STATE_DIR="${HOME}/.cache/flm-serve"
mkdir -p "${STATE_DIR}"

# Ensure exclusive access to /dev/accel/accel0
"${ROOT_DIR}/scripts/stop_xdna_vision.sh" >/dev/null 2>&1 || true
"${ROOT_DIR}/scripts/stop_loom_npu.sh" >/dev/null 2>&1 || true
"${ROOT_DIR}/scripts/stop_flm_vision.sh" >/dev/null 2>&1 || true

echo "Starting FastFlowLM NPU VLM (${MODEL}) on 127.0.0.1:${PORT} (pmode=${PMODE})..."
systemd-run --user --unit=waypilot-flm \
  --property=LimitMEMLOCK=infinity \
  --setenv="XILINX_XRT=${XRT_PREFIX}" \
  --setenv="LD_LIBRARY_PATH=${XRT_PREFIX}/lib" \
  /usr/bin/flm serve "${MODEL}" \
    --port "${PORT}" \
    --pmode "${PMODE}" \
    --ctx-len "${CTX_LEN}" \
    --img-pre-resize 1 >/dev/null

echo "${MODEL}" > "${STATE_DIR}/flm.model"
echo "${PORT}" > "${STATE_DIR}/flm.port"

for _ in $(seq 1 120); do
  if curl -fsS "http://127.0.0.1:${PORT}/v1/models" >/dev/null 2>&1; then
    echo "READY: FastFlowLM (${MODEL}) at http://127.0.0.1:${PORT}/v1 (unit=waypilot-flm.service)"
    exit 0
  fi
  if ! systemctl --user is-active --quiet waypilot-flm.service; then
    echo "ERROR: waypilot-flm.service exited early. Journal:"
    journalctl --user -u waypilot-flm.service -n 25 --no-pager || true
    exit 1
  fi
  sleep 0.25
done

echo "WARNING: Timed out waiting for FastFlowLM readiness."
journalctl --user -u waypilot-flm.service -n 25 --no-pager || true
exit 1
