#!/usr/bin/env bash
set -euo pipefail
STATE_DIR="${HOME}/.cache/flm-serve"
systemctl --user stop waypilot-flm.service 2>/dev/null || true
systemctl --user reset-failed waypilot-flm.service 2>/dev/null || true
rm -f "${STATE_DIR}/flm.pid" "${STATE_DIR}/flm.port" "${STATE_DIR}/flm.model"
echo "Stopped FastFlowLM (waypilot-flm.service)."
