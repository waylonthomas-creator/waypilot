# Source this file to put the matched XRT 2.28.0 + amdxdna plugin on PATH & LD_LIBRARY_PATH:
#   source "/home/way/Projects/Linux General/waypilot/env.sh"

_XDNA_STACK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export XILINX_XRT="${_XDNA_STACK_DIR}/opt/xrt/usr"
export PATH="${XILINX_XRT}/bin:${_XDNA_STACK_DIR}/.venv/bin:${PATH}"
export LD_LIBRARY_PATH="${XILINX_XRT}/lib${LD_LIBRARY_PATH:+:${LD_LIBRARY_PATH}}"
unset _XDNA_STACK_DIR
