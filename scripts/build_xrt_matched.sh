#!/usr/bin/env bash
# Builds matched userspace-only XRT + xrt-plugin-amdxdna (-nokmod, NO DKMS)
# from https://github.com/amd/xdna-driver for Linux kernels 6.14+ / 7.x.
#
# Use ONLY if CachyOS's repo xrt + xrt-plugin-amdxdna have an ABI mismatch and
# you need native host XRT (for mlir-aie / IRON / custom C++ XRT apps).
# Not required for Loom xdna://0 or the Podman FlexMLRT YOLO sidecar.
set -euo pipefail

BUILD_DIR="${1:-/tmp/xdna-driver-build}"
PREFIX="${PREFIX:-/opt/xilinx/xrt}"

# Require at least 6 GiB free on the build filesystem (use /tmp tmpfs if RAM allows,
# or pass a directory on a larger disk as $1).
AVAIL_KB=$(df -Pk "$(dirname "$BUILD_DIR")" | awk 'NR==2 {print $4}')
AVAIL_GB=$((AVAIL_KB / 1024 / 1024))
if (( AVAIL_GB < 6 )); then
  echo "ERROR: ${BUILD_DIR} filesystem only has ${AVAIL_GB} GiB free (need >= 6 GiB)."
  echo "Tip: Pass a directory with more space, e.g.:"
  echo "     $0 /tmp/xdna-driver-build   (tmpfs has ~31 GiB RAM available)"
  exit 1
fi

echo "Building matched XRT + amdxdna userspace plugin (-nokmod, no DKMS) in: ${BUILD_DIR}"
echo "Checking required build tools..."
for tool in git cmake ninja g++ pkg-config; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    echo "Missing build tool: $tool"
    echo "Install with: sudo pacman -S --needed base-devel cmake ninja boost pybind11 protobuf rapidjson libdrm util-linux"
    exit 1
  fi
done

mkdir -p "$BUILD_DIR"
if [[ ! -d "$BUILD_DIR/xdna-driver/.git" ]]; then
  git clone --depth 1 --recurse-submodules --shallow-submodules \
    https://github.com/amd/xdna-driver.git "$BUILD_DIR/xdna-driver"
fi

echo
echo "Step 1/2: Building XRT base + NPU userspace..."
pushd "$BUILD_DIR/xdna-driver/xrt/build" >/dev/null
./build.sh -npu -opt
popd >/dev/null

echo
echo "Step 2/2: Building XDNA XRT plugin (-nokmod, uses mainline kernel amdxdna)..."
pushd "$BUILD_DIR/xdna-driver/build" >/dev/null
./build.sh -release -nokmod
popd >/dev/null

echo
echo "Build complete! Artifacts are in:"
echo "  XRT:    $BUILD_DIR/xdna-driver/xrt/build/Release/"
echo "  Plugin: $BUILD_DIR/xdna-driver/build/Release/"
echo "Install into ${PREFIX} (or extract the generated .tar.gz) and run:"
echo "  source ${PREFIX}/setup.sh && xrt-smi examine"
