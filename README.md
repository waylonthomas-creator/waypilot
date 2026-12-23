# XDNA 2 NPU Stack (AMD Ryzen AI Max+ 395 / Strix Halo + Loom Qwen4-35B-A3B)

Complete, hardware-verified **XDNA 2 (`1022:17f0` / 6×8 AIE2P)** NPU vision & desktop/game control stack on CachyOS Linux alongside **Qwen4-35B-A3B** on Loom/Lemonade.

## Verified Hardware & Benchmarks

| Component | Measured Result on Your Strix Halo | GPU Load |
|---|---|---|
| **Matched Host XRT** (`opt/xrt/usr`, XRT `2.28.0`) | `xrt-smi validate`: `73.0 µs` latency, `93,567 ops/s` — **PASSED** | 0% |
| **Option B — XDNA 2 YOLO Sidecar** (`yolov8n-320`, FlexMLRT) | **`9.59 ms` min / `10.80 ms` p50 / `74.0 FPS`** | 0% |
| **Option B — OmniParser v2 UI Detector** (`omniparser-icon-320`, YOLO11m) | **`26.62 ms` min / `28.65 ms` p50 / `25.9 FPS`** | 0% |
| **Option A — FastFlowLM NPU VLM** (`minicpm-v-4.7:1b`) | **`0.66–0.82 s` TTFT / `~70 tok/s` decode** (`1.2–2.3 s` total) | 0% |
| **Loom Native XDNA 2 HAL** (`loom-serve v0.3.0`) | `xdna://0?columns=8` (`amd.xdna.strix_halo.17f0_11`) — **OK** | 0% |

## Switching Between Option A and Option B (`/dev/accel/accel0`)

Only one NPU runtime should actively hold `/dev/accel/accel0` at a time. Switch cleanly in one command:

```bash
cd "/home/way/Projects/Linux General/waypilot"

./scripts/npu_mode.sh status                    # Check what owns /dev/accel/accel0
./scripts/npu_mode.sh option-a minicpm-v-4.7:1b # Option A: FastFlowLM NPU VLM (:52625)
./scripts/npu_mode.sh option-b yolov8n-320      # Option B: 10.8 ms YOLO sidecar (:5555)
./scripts/npu_mode.sh option-b omniparser-icon-320  # Option B: OmniParser v2 UI icon detector
./scripts/npu_mode.sh off                       # Stop all NPU services
```

## Quick Tests

```bash
# Option A (FastFlowLM NPU VLM) test:
PYTHONPATH=src .venv/bin/python src/flm_vision_client.py

# Option B + Qwen4 Loom operator demo (dry-run by default; add --execute to click/type):
PYTHONPATH=src .venv/bin/python src/qwen4_operator_demo.py "Click the Review button"

# Start MCP 2.x stdio server (exposes both Option A & Option B tools to any MCP client):
PYTHONPATH=src .venv/bin/python src/desktop_game_mcp.py

# Shell helper for matched XRT 2.28.0 + flm:
source "/home/way/Projects/Linux General/waypilot/env.sh"
```
