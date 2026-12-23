#!/usr/bin/env bash
set -euo pipefail

echo "Installing CachyOS host packages for XDNA 2 NPU vision + desktop/game input..."
echo "Packages:"
echo "  - podman              (~86 MiB) : runs the self-contained Strix Halo XDNA 2 YOLO/FlexMLRT sidecar"
echo "  - xrt                 (~42 MiB) : Xilinx Runtime userspace library + xrt-smi"
echo "  - xrt-plugin-amdxdna  (~0.6 MiB): XRT XDNA userspace shim for /dev/accel/accel0"
echo "  - ydotool             (~0.5 MiB): Linux uinput mouse/keyboard injection for Wayland + games"
echo

sudo pacman -S --needed podman xrt xrt-plugin-amdxdna ydotool

echo
echo "Checking rootless podman subuid/subgid configuration..."
if ! grep -q "^${USER}:" /etc/subuid 2>/dev/null; then
  echo "Configuring subuid/subgid for ${USER}..."
  sudo usermod --add-subuids 100000-165535 --add-subgids 100000-165535 "${USER}"
fi

echo
echo "Testing host xrt-smi examine..."
if xrt-smi examine; then
  echo "Host XRT + amdxdna plugin: OK"
else
  echo
  echo "NOTE: xrt-smi examine failed — CachyOS sometimes has version skew between"
  echo "      xrt (e.g. 2.25.x) and xrt-plugin-amdxdna (e.g. 2.21.x)."
  echo "  - The Podman XDNA 2 Vision sidecar (./scripts/start_xdna_vision.sh) is UNAFFECTED"
  echo "    because it bundles its own matched XRT + FlexMLRT userspace."
  echo "  - If you also need host xrt-smi / mlir-aie, run ./scripts/build_xrt_matched.sh"
fi
