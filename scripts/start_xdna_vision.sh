#!/usr/bin/env bash
# Starts the Strix Halo XDNA 2 YOLO compiler + FlexMLRT inference worker
# via rootless Podman, bound to /dev/accel/accel0 and tcp://127.0.0.1:5555.
#
# Usage:
#   Place a static-shape YOLO ONNX file in ./models/<name>.onnx, then run:
#     ./scripts/start_xdna_vision.sh <name>
#   Example:
#     ./scripts/start_xdna_vision.sh yolov9-s-320
#
# Note: First run compiles the ONNX model to a cached XDNA 2 binary (.rai)
#       in ./data (takes ~5-15 min once); subsequent startups are instant.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
IMAGE="${XDNA_VISION_IMAGE:-ghcr.io/mitchins/frigate-xdna:0.1.2}"
CONTAINER_NAME="${XDNA_VISION_CONTAINER:-waypilot-npu-vision}"
PORT="${XDNA_VISION_PORT:-5555}"
MODEL_NAME="${1:-${FXDNA_MODEL:-}}"

if ! command -v podman >/dev/null 2>&1; then
  echo "ERROR: podman is not installed. Run ./scripts/install_host_deps.sh first."
  exit 1
fi

if [[ ! -e /dev/accel/accel0 ]]; then
  echo "ERROR: /dev/accel/accel0 not found."
  exit 1
fi

if [[ -z "$MODEL_NAME" ]]; then
  echo "Usage: $0 <model_stem_in_models_dir>"
  echo "Available ONNX files in ${ROOT_DIR}/models:"
  ls -1 "${ROOT_DIR}/models"/*.onnx 2>/dev/null || echo "  (none yet — place a static-shape YOLO .onnx file in ${ROOT_DIR}/models/)"
  exit 1
fi

MODEL_STEM="${MODEL_NAME%.onnx}"
if [[ ! -f "${ROOT_DIR}/models/${MODEL_STEM}.onnx" ]]; then
  echo "ERROR: ${ROOT_DIR}/models/${MODEL_STEM}.onnx not found."
  exit 1
fi

NPU_GID="$(stat -c %g /dev/accel/accel0)"
mkdir -p "${ROOT_DIR}/data" "${ROOT_DIR}/models"

# Stop any prior container cleanly
podman rm -f "${CONTAINER_NAME}" >/dev/null 2>&1 || true

echo "Starting ${CONTAINER_NAME} (${IMAGE}) on /dev/accel/accel0 (GID=${NPU_GID})..."
echo "  Model:    local://${MODEL_STEM}"
echo "  Endpoint: tcp://127.0.0.1:${PORT}"
echo "  Cache:    ${ROOT_DIR}/data"

# In rootless Podman, map container UID/GID 10001 -> host user so ./data and ./models
# are writable with native ownership. /dev/accel/accel0 is crw-rw-rw- on this host.
podman run -d \
  --name "${CONTAINER_NAME}" \
  --init \
  --userns=keep-id:uid=10001,gid=10001 \
  --device /dev/accel/accel0:/dev/accel/accel0 \
  --security-opt no-new-privileges:true \
  --cap-drop ALL \
  --ulimit memlock=-1:-1 \
  --cpus 8 \
  --memory 8g \
  --pids-limit 512 \
  -p "127.0.0.1:${PORT}:5555" \
  -e "FXDNA_MODELS=local://${MODEL_STEM}" \
  -e "FXDNA_DATA_DIR=/data" \
  -e "FXDNA_ENDPOINT=tcp://0.0.0.0:5555" \
  -e "FXDNA_LOG_LEVEL=info" \
  -v "${ROOT_DIR}/data:/data" \
  -v "${ROOT_DIR}/models:/models:ro" \
  "${IMAGE}"

echo
echo "Container started. Watch compile/ready progress with:"
echo "  podman logs -f ${CONTAINER_NAME}"
