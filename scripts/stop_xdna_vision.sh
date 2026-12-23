#!/usr/bin/env bash
set -euo pipefail
CONTAINER_NAME="${XDNA_VISION_CONTAINER:-waypilot-npu-vision}"
if command -v podman >/dev/null 2>&1; then
  podman stop -t 30 "${CONTAINER_NAME}" 2>/dev/null || true
  podman rm -f "${CONTAINER_NAME}" 2>/dev/null || true
  echo "Stopped ${CONTAINER_NAME}."
else
  echo "podman not installed."
fi
