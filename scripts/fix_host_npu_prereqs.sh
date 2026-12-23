#!/usr/bin/env bash
# Fixes the two remaining CachyOS host prerequisites for XDNA 2 NPU:
#   1. Raises memlock limit from 8 MB to unlimited (required by FastFlowLM & Podman FlexMLRT)
#   2. Installs build dependencies needed to compile a matched libxrt_driver_xdna.so.2
#      for CachyOS's xrt 2.25.0 (fixing the 2.25.0 vs 2.21.75 symbol mismatch).
set -euo pipefail

echo "1) Raising memlock limit to unlimited for user '${USER}'..."
printf '%s soft memlock unlimited\n%s hard memlock unlimited\n' "${USER}" "${USER}" \
  | sudo tee /etc/security/limits.d/99-npu-memlock.conf >/dev/null

# Also ensure user systemd services inherit unlimited memlock
sudo mkdir -p /etc/systemd/system/user@.service.d
printf '[Service]\nLimitMEMLOCK=infinity\n' \
  | sudo tee /etc/systemd/system/user@.service.d/99-npu-memlock.conf >/dev/null

echo "2) Installing build deps for matched amd/xdna-driver userspace (-nokmod)..."
sudo pacman -S --needed cmake boost pybind11 rapidjson opencl-headers

echo
echo "Done! Log out and back in (or reboot) so the unlimited memlock limit takes effect,"
echo "then verify with: ulimit -l   (should print 'unlimited')."
