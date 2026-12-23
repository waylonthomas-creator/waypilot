#!/usr/bin/env bash
# Starts a dedicated Loom v0.3.0 server bound to the XDNA 2 NPU (xdna://0?columns=8)
# on a separate port (default 8003) so it runs alongside your GPU Qwen4 Loom server (8002).
set -euo pipefail

LOOM_BIN="${LOOM_BIN:-/home/way/.cache/lemonade/bin/loom/releases/v0.3.0}"
PORT="${LOOM_NPU_PORT:-8003}"
STATE_DIR="${HOME}/.cache/loom-serve"
MODEL_ARG="${1:-}"

mkdir -p "${STATE_DIR}"

if [[ -f "${STATE_DIR}/xdna-npu.pid" ]]; then
  OLD_PID="$(cat "${STATE_DIR}/xdna-npu.pid")"
  if kill -0 "$OLD_PID" 2>/dev/null; then
    echo "Loom NPU server already running (PID=${OLD_PID}, port=${PORT})."
    exit 0
  fi
fi

ARGS=(
  --device='xdna://0?columns=8'
  --pool_backing=fixed
  --listen="127.0.0.1:${PORT}"
)
if [[ -n "$MODEL_ARG" ]]; then
  ARGS+=(--model="${MODEL_ARG}")
fi

echo "Starting Loom v0.3.0 on xdna://0?columns=8 (127.0.0.1:${PORT})..."
nohup "${LOOM_BIN}/loom-serve" "${ARGS[@]}" >"${STATE_DIR}/xdna-npu.log" 2>&1 &
PID=$!
echo "$PID" > "${STATE_DIR}/xdna-npu.pid"
echo "$PORT" > "${STATE_DIR}/xdna-npu.port"

for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:${PORT}/v1/status" >/dev/null 2>&1; then
    echo "READY: http://127.0.0.1:${PORT}/v1/status (PID=${PID})"
    exit 0
  fi
  if ! kill -0 "$PID" 2>/dev/null; then
    echo "ERROR: loom-serve exited early. Log:"
    cat "${STATE_DIR}/xdna-npu.log"
    exit 1
  fi
  sleep 0.25
done

echo "WARNING: Timed out waiting for readiness. Check ${STATE_DIR}/xdna-npu.log"
exit 1
