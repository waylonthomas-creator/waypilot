#!/usr/bin/env bash
# Installs prebuilt mlir-aie (XDNA 2 / AIE2P Python compiler stack) into .venv
# for custom IRON / MLIR-AIE kernels on Strix Halo.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV_PY="${ROOT_DIR}/.venv/bin/python"
MLIR_AIE_TAG="${MLIR_AIE_TAG:-v1.5.0}"
MLIR_AIE_VER="${MLIR_AIE_TAG#v}"

if [[ ! -x "$VENV_PY" ]]; then
  echo "ERROR: ${VENV_PY} not found. Create .venv first."
  exit 1
fi

echo "Installing mlir_aie==${MLIR_AIE_VER} wheel (~266 MB download) into ${ROOT_DIR}/.venv..."
uv pip install --python "$VENV_PY" \
  "mlir_aie==${MLIR_AIE_VER}" \
  -f "https://github.com/Xilinx/mlir-aie/releases/expanded_assets/${MLIR_AIE_TAG}"

"$VENV_PY" -c "import aie; print('mlir_aie import OK:', aie.__file__)"
