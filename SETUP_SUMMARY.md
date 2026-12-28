# Waypilot Setup & Architecture Summary (Strix Halo XDNA 2 NPU + Loom)

*Updated: 2026-12-28 · Workspace: `/home/way/Projects/Linux General/waypilot`*

---

## 1. Hardware & OS Platform

| Component | Details |
|---|---|
| **Machine** | ASUS ROG Flow Z13 (`GZ302EA`, BIOS `GZ302EA.314`) |
| **APU / CPU** | AMD Ryzen AI Max+ 395 ("Strix Halo", Zen 5, 32 threads) |
| **GPU** | AMD Radeon 8060S (`gfx1151`, RDNA 3.5, 40 CUs, `rdna://0`) |
| **NPU** | AMD XDNA 2 (`1022:17f0:11`, `0000:c5:00.1`, `aie2p`, `6×8` array, `/dev/accel/accel0`, GID `987`) |
| **NPU Firmware / Driver** | Mainline `amdxdna` (`v0.10`), FW `1.1.2.65` |
| **Memory** | 64 GB unified RAM (`61.9 GiB` usable) |
| **OS / Desktop** | CachyOS (Arch-based), Kernel `7.4.0-1-cachyos`, KDE Plasma 6 Wayland (`eDP-1` `2560×1600` @ 1.75× scale + optional HDMI TV), `/` `201 GiB` Btrfs |
| **Key Remapper** | Toshy (`xwaykeyz`) — macOS shortcuts active; `waypilot-keyboard` added to Toshy `ignore_devices` |

---

## 2. System Architecture (`GPU Thinks → NPU Sees → CPU Acts & Listens`)

Workloads are split across all three compute engines, with fast deterministic paths and Python safety guards ahead of the LLM:

```text
[Physical Keyboard / Mic]
   ├── Copilot Key (Hold = Talk, Tap = Type) / ⌃⌥Space (Type) / ⌃⌥V (Voice or Continuous Preview)
   ├── Zen 5 CPU faster-whisper base.en (~120 ms, 0% GPU/NPU) + listen-ahead while talking
   └── Global Safety (⌃⌥Esc E-STOP, ⌃⌥U Resume, ⌃⌥D Dev Boxes, ⌃⌥B Repro 45s, ⌃⌥N NPU Toggle)
                                        │
                                        ▼
[waypilot-agentd (Unix Socket Daemon — Ordered Pipeline)]
   1. Corrections (`corrections.py`): "no, I meant Firefox"
   2. Multi-step splitter (`steps.py`, `agent_steps.py`): splits exact leading commands
   3. Zero-LLM exact commands (`quick_commands.py`): apps, websites, site searches, levels, scroll, keys, typing
   4. Click-by-name (`click_target.py`, `agent_clicks.py`, `screen_map.py`, `frame_finder.py`): CDP DOM or NPU+OCR
   5. LLM fallback (GPU Radeon 8060S — Lemonade :13305 + Loom `Qwen4-35B-A3B-Uncensored`) with 39 tools
   * Guards: `live_execute` master switch, `Hands` mouse yield, `sending.py` countdown, `CloseGuard`, `LevelGuard`, `ScreenGuard`, `ClickGuard`, `action_check`
                                        │
                                        ▼
[NPU — XDNA 2 (`/dev/accel/accel0`, exclusive mode switched via `npu_mode.sh`)]
   ├── Option B (Default, :5555 ZMQ): Podman FlexMLRT sidecar (`ghcr.io/mitchins/frigate-xdna:0.1.2`)
   │     • `omniparser-icon-640` (Default — 63 ms p50, 15.8 FPS)
   │     • `omniparser-icon-320` (28.7 ms p50) & `yolov8n-320` (10.8 ms p50) cached in `data/`
   ├── Option A (:52625 HTTP): FastFlowLM v1.0.17 (`waypilot-flm.service`, `minicpm-v-4.7:1b`)
   └── Native Loom NPU (:8003 HTTP): `loom-serve --device='xdna://0?columns=8'`
                                        │
                                        ▼
[CPU / Wayland Perception, Hands & Overlay]
   ├── PipeWire Capture (`pipewire_capture_daemon.py` → `/dev/shm/waypilot-frame.json`, ~3.4 ms)
   ├── Multi-Monitor Mapping (`screen_layout.py` + `monitors.py`) → `/dev/uinput` (`INPUT_PROP_DIRECT`)
   ├── Single Floating Bar & Click Effects (`overlay_hud.py`, `bar_view.py`, `click_effect.py`)
   └── Local CPU TTS (`voice_tts.py`, Piper `en_US-lessac-medium`, ~74 ms warm, 0% GPU/NPU)
```

---

## 3. Verified Live Benchmarks (Measured on This Machine)

| Layer / Component | Measured Performance | GPU Load |
|---|---|---|
| **Matched Host XRT `2.28.0`** (`xrt-smi validate`) | `73.0 µs` dispatch latency · `93,567 ops/s` · `gemm` PASSED | 0% |
| **Option B — `yolov8n-320` on XDNA 2 NPU** | **`9.59 ms` min / `10.80 ms` p50 (`74.0 FPS`)** | 0% |
| **Option B — `omniparser-icon-320` on NPU** | **`26.62 ms` min / `28.65 ms` p50 (`25.9 FPS`)** | 0% |
| **Option B — `omniparser-icon-640` on NPU (Default)** | **`61.93 ms` min / `63.14 ms` p50 (`15.8 FPS`)** · 20 vs 0 boxes on 4K | 0% |
| **Option A — FastFlowLM `minicpm-v-4.7:1b` on NPU** | **`0.66–0.82 s` TTFT · `~70 tok/s` decode** | 0% |
| **PipeWire `/dev/shm` Capture** | **`3.43–7.15 ms`** | ~0% |
| **Push-to-Talk ASR (`faster-whisper base.en` INT8, Zen 5)** | **`~120 ms`** (25–160 ms) | 0% |
| **Exact Commands / Clicks by Name / Qwen Fallback** | **`0.2–0.3 s`** / **`~1.2 s`** / **`2–13 s`** | 0% / 0% / GPU |
| **Spoken Voice Replies (`piper-tts en_US-lessac-medium`)** | **`~74 ms` warm CPU synthesis (`pw-play`)** | 0% |

---

## 4. Controls, Hotkeys & Desktop Shortcuts

Toshy (`xwaykeyz`) remaps physical `Left Ctrl → ⌃` and `Left Win → ⌥`. All hotkeys exclude `⌘ Cmd` (`KEY_RIGHTCTRL`) and stay clear of KDE shortcuts:

| Physical Keys | Label | Action |
|---|---|---|
| **Copilot key** | **Copilot** | Primary shortcut: **hold to talk**, **tap to open/close type box** |
| **`Left Ctrl` + `Left Win` + `Space`** | **`⌃⌥Space`** | Toggle the floating type box (`Live` / `Dry run`, `/dev`, `/scan`, `/run <macro>`, `/reset`) |
| **`Left Ctrl` + `Left Win` + `V`** | **`⌃⌥V`** | Hold for Push-to-Talk (or tap in `shortcut_mode = "toggle"` for local continuous preview) |
| **`Left Ctrl` + `Left Win` + `D`** | **`⌃⌥D`** | Toggle **Developer Overlay Mode** (click-through cyan NPU + green OCR boxes & X/Y rulers) |
| **`Left Ctrl` + `Left Win` + `Esc`** | **`⌃⌥Esc`** | **Instant Emergency Stop** (persists across restarts until resumed) |
| **`Left Ctrl` + `Left Win` + `U`** | **`⌃⌥U`** | **Resume** (`ARMED`) |
| **`Left Ctrl` + `Left Win` + `B`** | **`⌃⌥B`** | **Bookmark Last 45 s** of PipeWire frames to `repro_bundles/` |
| **`Left Ctrl` + `Left Win` + `N`** | **`⌃⌥N`** | **Toggle NPU Mode** (Option B OmniParser ↔ Option A FastFlowLM) |

### Desktop Shortcuts
- `/home/way/Desktop/Start-Waypilot.desktop` → `scripts/start_all.sh`
- `/home/way/Desktop/Stop-Waypilot.desktop` → `scripts/stop_all.sh`

---

## 5. Services, Ports & IPC

| Service / Container | Endpoint / Interface | Purpose |
|---|---|---|
| `lemond.service` (user systemd) | `http://127.0.0.1:13305/api/v1` | Lemonade server hosting Loom `Qwen4-35B-A3B-Uncensored-UD-Q4_K_XL-Loom` |
| `waypilot-npu-vision` (rootless Podman) | `tcp://127.0.0.1:5555` (ZMQ) | **Option B** XDNA 2 FlexMLRT OmniParser v2 sidecar (`.rai` cache in `data/`) |
| `waypilot-flm.service` (user systemd) | `http://127.0.0.1:52625/v1` | **Option A** FastFlowLM NPU VLM (`minicpm-v-4.7:1b`, matched XRT `2.28.0`) |
| `waypilot-agentd.service` (user systemd) | `$XDG_RUNTIME_DIR/waypilot-agentd.sock` | Warm agent daemon (multi-turn context, guards, steps, click-by-name, TTS) |
| `waypilot-pipewire.service` (user systemd) | `/dev/shm/waypilot-frame.json` | Persistent KDE Portal + GStreamer PipeWire frame stream |
| `waypilot-hotkeys.service` (user systemd) | `/dev/shm/waypilot-control.json` | Global `evdev` hotkeys, `faster-whisper`, listen-ahead, continuous preview |
| `waypilot-overlay.service` (user systemd) | `/dev/shm/waypilot-overlay.json` | GTK4 Layer-Shell single floating bar, countdown, click effects & Dev Mode boxes |

---

## 6. MCP Server (`waypilot mcp` — 39 Tools)

Registered in `~/.gemini/config/mcp_config.json` (portable template in `mcp_config.example.json`). All tools respect `live_execute = false` and Emergency Stop:

- **Perception & Visual Control:** `npu_status`, `get_screen_state`, `see_screen`, `zoom_region`, `click_element`, `click_xy`, `hold_key`, `move_mouse_rel`, `scroll`, `drag`, `paste_text`, `type_text`, `inspect_crop`, `analyze_screen_flm`, `run_reflex_procedure`, `get_debug_history`, `save_repro_bundle`
- **OS-Native Desktop & Monitors:** `list_windows`, `launch_app`, `focus_window`, `open_url`, `set_level`, `switch_monitor`, `system_info`
- **Chrome CDP Bridge (`127.0.0.1:9222`):** `browser_list_tabs`, `browser_switch_tab`, `browser_navigate`, `browser_get_elements`, `browser_click`, `browser_fill`, `browser_read_page`
- **Context & Memory:** `read_clipboard`, `find_recent_files`, `remember_fact`, `forget_fact`
- **Saved Reflex Workflows:** `save_workflow`, `list_workflows`, `run_workflow`, `delete_workflow`

---

## 7. Project Directory Map (`/home/way/Projects/Linux General/waypilot`)

- **`AGENTS.md` / `README.md`** — Agent handoff & rules (`AGENTS.md`), user guide (`README.md`), visual clicking walkthrough (`docs/VISUAL_CLICKING.md`).
- **`env.sh` & `opt/xrt/usr/`** — Locally built matched XRT `2.28.0` + `libxrt_driver_xdna.so.2.28.0` (`-nokmod`).
- **`models/` & `data/`** — Static ONNX models (`omniparser-icon-640/320`, `yolov8n-320`) and persistent XDNA 2 `.rai` cache (not in Git).
- **`tests/`** — 21 pytest suites (`pytest -q`, isolated from real desktop, NPU, mic, and input devices via `tests/conftest.py`).
- **`src/waypilot/`**:
  - **Core Daemon & IPC:** `agent_daemon.py` (lifecycle, LLM loop, dispatch, countdown), `agent_steps.py` (exact commands & multi-step runner), `agent_clicks.py` (click-by-name runner), `agent_ipc.py` (Unix socket client/server), `tool_schemas.py` (system prompt & OpenAI tool schemas).
  - **Safety & Reliability Guards:** `click_target.py`, `frame_finder.py`, `cross_finder.py`, `sending.py`, `hands.py`, `close_guard.py`, `level_guard.py`, `screen_guard.py`, `action_check.py`, `corrections.py`, `steps.py`, `quick_commands.py`.
  - **Vision, Monitors & Hands:** `screen_map.py`, `screen_layout.py`, `monitors.py`, `ocr_lines.py`, `capture.py`, `pipewire_capture_daemon.py`, `xdna_vision_client.py`, `flm_vision_client.py`, `qwen4_agent.py`, `reflex_engine.py`, `atspi_helper.py`, `input_ctrl.py`, `desktop_ops.py`, `browser_cdp.py`, `system_info.py`.
  - **Voice, Overlay & UX:** `hotkey_daemon.py`, `voice_asr.py`, `voice_tts.py`, `listen_ahead.py`, `continuous_voice.py`, `voice_preview.py`, `overlay_hud.py`, `bar_view.py`, `click_effect.py`, `typed_command.py`, `control_bus.py`.
  - **Memory, Workflows, Privacy & CLI:** `cli.py`, `config.py`, `desktop_game_mcp.py`, `memory_store.py`, `workflows.py`, `private_files.py`, `trace.py`, `timeline.py`, `race.py`, `ring_buffer.py`.

---

## 8. Key Operational Notes

1. **Master Dry-Run Switch:** `live_execute = false` in `~/.config/waypilot/config.toml` blocks all real desktop/browser/input actions across voice, typed, CLI, workflows, and MCP without restarting.
2. **Exclusive NPU Access:** Only one runtime holds `/dev/accel/accel0` at a time (`Option B waypilot-npu-vision`, `Option A waypilot-flm`, or `Loom NPU`). Switch via `waypilot mode` or `⌃⌥N`.
3. **Unlimited Memlock:** `/etc/security/limits.d/99-npu-memlock.conf` and `/etc/systemd/system/user@.service.d/99-npu-memlock.conf` set `memlock = unlimited`.
4. **Lemonade Models After Reboot:** `~/.cache/huggingface/hub/` Loom models symlink to the Windows NTFS partition (`/run/media/way/303ADDAA3ADD6CFA`); mount it before restarting `lemond.service`.
5. **Diagnostics & Tracing:**
   - Summary history (no secrets): `~/.cache/waypilot/agent_history.log` & `last_agent_run.log`
   - Detailed trace (opt-in): `waypilot trace on` → `~/.cache/waypilot/trace.log` (`waypilot trace off` / `clear`)
   - Service journals: `journalctl --user -u waypilot-agentd -u waypilot-hotkeys -u waypilot-overlay -u waypilot-pipewire -n 30 --no-pager`
