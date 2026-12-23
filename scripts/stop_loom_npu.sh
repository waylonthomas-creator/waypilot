#!/usr/bin/env bash
set -euo pipefail
STATE_DIR="${HOME}/.cache/loom-serve"
PID_FILE="${STATE_DIR}/xdna-npu.pid"
if [[ ! -f "$PID_FILE" ]]; then
  echo "No Loom NPU PID file found."
  exit 0
fi
PID="$(cat "$PID_FILE")"
if kill -0 "$PID" 2>/dev/null && ps -p "$PID" -o comm= | grep -q "loom-serve"; then
  kill "$PID"
  echo "Stopped Loom NPU server (PID=${PID})."
else
  echo "Stale PID file (PID=${PID} not running)."
fi
rm -f "$PID_FILE" "${STATE_DIR}/xdna-npu.port"
