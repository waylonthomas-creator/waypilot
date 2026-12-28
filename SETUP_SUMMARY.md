# Local Strix Halo XDNA 2 NPU + Qwen4 Loom Skydive Setup Summary

*Generated: 2026-12-23 · Workspace: `/home/way/Projects/Linux General/waypilot`*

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
| **OS / Desktop** | CachyOS (Arch-based), Kernel `7.4.0-1-cachyos`, KDE Plasma 6 Wayland (`2560×1600` @ 1.75× scale, `wayland-1`), `/` resized to `201 GiB` Btrfs |
| **Key Remapper** | Toshy (`xwaykeyz`) — macOS shortcuts active on `GZ302EA-Keyboard` |

---

## 2. System Architecture (`GPU Thinks → NPU Sees → CPU Acts & Listens`)

Workloads are split across your three compute engines to avoid GPU/NPU contention:

```text
[Physical Keyboard / Mic]
   ├── Type-to-Control (⌃⌥Space) ──► GTK4 Layer-Shell Command Bar
   ├── Push-to-Talk   (Hold ⌃⌥V) ──► PipeWire Mic + Zen 5 CPU faster-whisper (~25–160 ms, 0% GPU/NPU)
   └── Global Safety  (⌃⌥Esc/R/B/N) ► evdev Hotkey Daemon + Always-On 45s Frame/Input Ring Buffer
                                        │
                                        ▼
[GPU — Radeon 8060S (`amdgpu://`)]
   └── Lemonade (:13305) + AMD Loom v0.3.0 (`Qwen4-35B-A3B-Uncensored-UD-Q4_K_XL-Loom`, `--preset=vision-mtp`)
       • Multi-turn tool calling, planning, reasoning, and Set-of-Marks visual verification (`see_screen`)
                                        │
                                        ▼
[NPU — XDNA 2 (`/dev/accel/accel0`, exclusive mode switched via `npu_mode.sh`)]
   ├── Option B (Default, :5555 ZMQ): Podman FlexMLRT sidecar (`ghcr.io/mitchins/frigate-xdna:0.1.2`)
   │     • `omniparser-icon-640` (default model: Microsoft OmniParser v2 UI icon detector)
   │     • `omniparser-icon-320` (faster, lower-resolution OmniParser v2 variant, 4× tiled for taskbar/bars)
   │     • `yolov8n-320` (fast 80-class object/game detector)
   ├── Option A (:52625 HTTP): FastFlowLM v1.0.17 (`waypilot-flm.service`, `minicpm-v-4.7:1b` NPU VLM)
   └── Native Loom NPU (:8003 HTTP): `loom-serve v0.3.0 --device='xdna://0?columns=8'`
                                        │
                                        ▼
[CPU / Wayland Perception & Hands]
   ├── Screen Capture: Persistent KDE Portal + GStreamer PipeWire daemon → `/dev/shm/waypilot-frame.json` (~3.4 ms)
   ├── Desktop Tree:   AT-SPI2 Layer 0 helper (~3.4–8 ms) + RapidOCR fallback
   ├── Input Hands:    Native Linux `/dev/uinput` (`evdev.UInput` with `INPUT_PROP_DIRECT`: abs clicks, held game keys, relative 3D camera mouse)
   └── Overlay HUD:    GTK4 + `Gtk4LayerShell` one small bar (status, answers, type box) & a light that glides to each click
```

---

## 3. Verified Live Benchmarks (Measured on This Machine)

| Layer / Component | Measured Performance | GPU Load |
|---|---|---|
| **Matched Host XRT `2.28.0`** (`xrt-smi validate`) | `73.0 µs` dispatch latency · `93,567 ops/s` · `gemm` PASSED | 0% |
| **Option B — `yolov8n-320` on XDNA 2 NPU** | **`9.59 ms` min / `10.80 ms` p50 / `12.25 ms` p95 (`74.0 FPS`)** | 0% |
| **Option B — OmniParser v2 (`omniparser-icon-320`) on NPU** | **`26.62 ms` min / `28.65 ms` p50 / `30.99 ms` p95 (`25.9 FPS`)** | 0% |
| **Option B — OmniParser v2 (`omniparser-icon-640`) on NPU (Default)** | **`61.93 ms` min / `63.14 ms` p50 / `64.15 ms` p95 (`15.8 FPS`)** · 20 vs 0 boxes on 4K! | 0% |
| **Option B — 4× Tiled Taskbar NPU Detection** | `~133 ms` across full `2560px` taskbar (29–30 crisp individual icon boxes) | 0% |
| **Option A — FastFlowLM `minicpm-v-4.7:1b` on NPU** | **`0.66–0.82 s` TTFT · `340–414 tok/s` prefill · `~70 tok/s` decode** (`1.2–2.3 s` total) | 0% |
| **PipeWire `/dev/shm` Capture (`2560×1600` / `3840×2160`)** | **`3.43 ms` – `7.15 ms`** *(~70× faster than `spectacle`)* | ~0% |
| **AT-SPI2 Accessibility Tree (Layer 0)** | **`3.4–8.4 ms`** | 0% |
| **Push-to-Talk ASR (`faster-whisper base.en` INT8, Zen 5)** | **`24.9 ms`** (VAD short) / **`159.9 ms`** (2 s full audio) | 0% |
| **Spoken Voice Replies (`piper-tts en_US-lessac-medium`, Zen 5)** | **`~74 ms` warm CPU synthesis (`pw-play`, auto-interrupted on `⌃⌥Esc` / `⌃⌥V`)** | 0% |
| **Live Click Accuracy (`see_screen` + Tiled NPU + Qwen4)** | Start button `(52, 1567)` & Chrome icon `(575, 1563)` — **dead-center** | Loom GPU |

---

## 4. Controls, Hotkeys & Desktop Shortcuts

### Toshy-Compatible Global Hotkeys
Because Toshy (`xwaykeyz`) remaps physical `Left Ctrl → Control (⌃)` (`KEY_LEFTMETA` in GUI, `KEY_LEFTCTRL` in terminals) and `Left Win → Option (⌥)` (`KEY_LEFTALT`), all hotkeys use **macOS `⌃⌥` (`Left Ctrl + Left Win`)** and explicitly exclude `⌘ Cmd` (`KEY_RIGHTCTRL`) for zero conflicts with Toshy or KDE:

| Physical Keys | macOS Label | Action |
|---|---|---|
| **Hold the Copilot key** | (`F23`) | **Push-to-Talk Voice Control**, same as `⌃⌥V` |
| **Tap the Copilot key** (under 0.3 s) | (`F23`) | **Type-to-Control** command bar, same as `⌃⌥Space` |
| **`Left Ctrl` + `Left Win` + `Space`** | **`⌃⌥Space`** | **Type-to-Control** floating command bar (`LIVE EXEC` / `DRY-RUN`, `/dev`, `/scan`, `/run <macro>`, `/reset`) |
| **Hold `Left Ctrl` + `Left Win` + `V`** | **Hold `⌃⌥V`** | **Push-to-Talk Voice Control** (release `V` to transcribe & send to Qwen4; replies spoken via Piper TTS) |
| **`Left Ctrl` + `Left Win` + `D`** | **`⌃⌥D`** | **Developer Overlay Mode** (draws live click-through cyan NPU + green OCR boxes, red click dots & X/Y edge rulers on screen) |
| **`Left Ctrl` + `Left Win` + `Esc`** | **`⌃⌥Esc`** | **Instant Emergency Stop** (blocks input, app, link and Chrome actions; stays on until Resume, also across a restart) |
| **`Left Ctrl` + `Left Win` + `U`** | **`⌃⌥U`** | **Resume** (`ARMED`) |
| **`Left Ctrl` + `Left Win` + `B`** | **`⌃⌥B`** | **Bookmark Last 45 s** (dumps frames + keystrokes to `repro_bundles/`) |
| **`Left Ctrl` + `Left Win` + `N`** | **`⌃⌥N`** | **Toggle NPU Mode** (Option B OmniParser v2 ↔ Option A FastFlowLM) |

### Desktop Shortcuts
- `/home/way/Desktop/Start-Waypilot.desktop` → runs `scripts/start_all.sh` (starts Option B OmniParser v2, PipeWire capture, HUD overlay & hotkeys).
- `/home/way/Desktop/Stop-Waypilot.desktop` → runs `scripts/stop_all.sh` (stops HUD, hotkeys, PipeWire, and all NPU runtimes).

---

## 5. Services, Ports & IPC

| Service / Container | Endpoint / Interface | Purpose |
|---|---|---|
| `lemond.service` (user systemd) | `http://127.0.0.1:13305/api/v1` | Lemonade server hosting `Qwen4-35B-A3B-Uncensored-UD-Q4_K_XL-Loom` (and `Qwen4-35B-A3B`, `Muse-Glimmer-1.5-30B`) via Loom v0.3.0 |
| `waypilot-npu-vision` (rootless Podman) | `tcp://127.0.0.1:5555` (ZMQ) | **Option B** XDNA 2 FlexMLRT YOLO / OmniParser v2 sidecar (compiled `.rai` cache in `data/`) |
| `waypilot-flm.service` (user systemd) | `http://127.0.0.1:52625/v1` | **Option A** FastFlowLM NPU VLM (`minicpm-v-4.7:1b`, backed by matched XRT `2.28.0`) |
| `waypilot-pipewire.service` (user systemd) | `/dev/shm/waypilot-frame.json` | Persistent KDE Portal + GStreamer PipeWire RGB frame stream (saves restore token in `~/.cache/waypilot/portal_restore_token`) |
| `waypilot-hotkeys.service` (user systemd) | `/dev/shm/waypilot-control.json` | Global `evdev` hotkeys, warm `faster-whisper`, and 45 s rolling PipeWire ring buffer |
| `waypilot-overlay.service` (user systemd) | `/dev/shm/waypilot-overlay.json` | GTK4 Layer-Shell overlay: bar with type box & click effect |

---

## 6. MCP Server Registration

Registered globally for Antigravity in `~/.gemini/config/mcp_config.json` (portable copy in `waypilot/mcp_config.example.json`) under server name **`waypilot`**, pointing at `Qwen4-35B-A3B-Uncensored-UD-Q4_K_XL-Loom` (`http://127.0.0.1:13305/api/v1/chat/completions`).

**39 exposed MCP tools:**
- **Perception & Visual Control:** `npu_status`, `see_screen`, `zoom_region`, `get_screen_state`, `click_element`, `click_xy`, `hold_key`, `move_mouse_rel`, `scroll`, `drag`, `paste_text`, `type_text`, `inspect_crop`, `analyze_screen_flm`, `run_reflex_procedure`, `get_debug_history`, `save_repro_bundle`
- **OS-Native Desktop:** `list_windows`, `launch_app`, `focus_window`, `open_url`, `switch_monitor`, `set_level`, `system_info`
- **Chrome CDP Bridge (`127.0.0.1:9222`):** `browser_list_tabs`, `browser_switch_tab`, `browser_navigate`, `browser_get_elements`, `browser_click`, `browser_fill`, `browser_read_page`
- **Context & Memory:** `read_clipboard`, `find_recent_files`, `remember_fact`, `forget_fact`
- **Saved Reflex Workflows:** `save_workflow`, `list_workflows`, `run_workflow`, `delete_workflow`

---

## 7. Project Directory Map (`/home/way/Projects/Linux General/waypilot`)

- **`env.sh`** — Sources matched XRT `2.28.0` (`opt/xrt/usr`) + `.venv/bin` onto `PATH` and `LD_LIBRARY_PATH`.
- **`opt/xrt/usr/`** — Locally built matched XRT `2.28.0` + `libxrt_driver_xdna.so.2.28.0` (`-nokmod`, fixes CachyOS's `2.25.0` vs `2.21.75` symbol mismatch without overwriting system packages).
- **`models/`** — Static-shape raw-YOLO ONNX models: `omniparser-icon-320.onnx`, `omniparser-icon-640.onnx`, `yolov8n-320.onnx`.
- **`data/`** — Persistent compiled XDNA 2 AIE2P (`.rai`) model cache for `waypilot-npu-vision` (do not delete to avoid recompiling).
- **`repro_bundles/`** — Saved 45-second timeline JSON + JPEG frame dumps from `⌃⌥B` or soft-lock triggers.
- **`scripts/`**:
  - `start_all.sh` / `stop_all.sh` — Full stack start/stop (used by desktop shortcuts).
  - `npu_mode.sh` — Exclusive `/dev/accel/accel0` switcher (`status | option-a | option-b | loom | off`).
  - `check_npu.sh` — Full hardware/driver/Loom/XRT/Podman/Lemonade health check.
  - `start_xdna_vision.sh` / `stop_xdna_vision.sh` — Option B Podman sidecar.
  - `start_flm_vision.sh` / `stop_flm_vision.sh` — Option A FastFlowLM systemd service.
  - `start_pipewire_capture.sh` / `stop_pipewire_capture.sh` — PipeWire `/dev/shm` capture daemon.
  - `start_skydive_hud.sh` / `stop_skydive_hud.sh` — Hotkey daemon + GTK4 Layer-Shell overlay.
  - `export_models.py` — Downloads & exports OmniParser v2 (padded `nc=1→2` in Conv2d head) & YOLOv8n to static ONNX.
  - `install_host_deps.sh`, `fix_host_npu_prereqs.sh`, `build_xrt_matched.sh`, `install_mlir_aie.sh` — Host setup/build helpers.
- **`src/waypilot/`**:
  - `agent_daemon.py` — Persistent warm Unix-socket daemon (`waypilot-agentd.service`) with multi-turn KV memory, auto-injected `[Desktop Context]` + `[User Memory]`, `frame_delta` verification, instant interruption, and local Piper TTS.
  - `cli.py` & `config.py` — Unified `waypilot` CLI (`start/stop/status/ask/chrome/workflow/memory/say/mode/mcp/config/doctor`) and `~/.config/waypilot/config.toml` loader.
  - `browser_cdp.py` — Chrome DevTools Protocol (`127.0.0.1:9222`) tab/DOM bridge + `waypilot chrome` persistent-profile launcher.
  - `memory_store.py` & `workflows.py` — Persistent personal memory (`memory.json`), recent files, clipboard read, and deterministic saved reflex workflows (`workflows.json`, `/run <macro>`).
  - `voice_asr.py` & `voice_tts.py` — Zen 5 CPU `faster-whisper` PTT ASR + `piper-tts` (`pw-play`) spoken replies (0% GPU/NPU).
  - `desktop_ops.py` — KDE Plasma 6 KWin scripting (`list_windows`, `focus_window`, `is_terminal_active`), `launch_app`, `open_url`, Klipper clipboard.
  - `qwen4_agent.py` — One-shot Qwen4 agent + `see_screen` Set-of-Marks & `zoom_region` precision NPU renderer.
  - `desktop_game_mcp.py` — MCP 2.x stdio server (39 tools).
  - `reflex_engine.py`, `xdna_vision_client.py`, `flm_vision_client.py` — 3-speed controller, auto-sizing XDNA 2 ZMQ client (`320`/`640`), FastFlowLM VLM client.
  - `capture.py`, `pipewire_capture_daemon.py`, `atspi_helper.py`, `input_ctrl.py`, `control_bus.py`, `ring_buffer.py`, `hotkey_daemon.py`, `overlay_hud.py`, `bar_view.py`, `typed_command.py` — PipeWire capture, AT-SPI2, `/dev/uinput`, E-stop/reticle bus, 45 s ring buffer, Toshy hotkeys, and the overlay with its bar.

---

## 8. Key Operational Notes & Gotchas

1. **Exclusive NPU Access:** Only one runtime should actively hold `/dev/accel/accel0` at a time (`Option B waypilot-npu-vision`, `Option A waypilot-flm`, or `Loom NPU`). Always switch via `./scripts/npu_mode.sh` or `⌃⌥N`.
2. **Unlimited Memlock Configured:** `/etc/security/limits.d/99-npu-memlock.conf` and `/etc/systemd/system/user@.service.d/99-npu-memlock.conf` set `memlock = unlimited` (required by both FastFlowLM and Podman FlexMLRT).
3. **Lemonade Models After Reboot:** Your `~/.cache/huggingface/hub/` Loom models currently symlink onto your Windows partition (`/run/media/way/303ADDAA3ADD6CFA`). If Lemonade shows empty models after a reboot, mount the Windows drive and run `systemctl --user restart lemond.service` (or copy the Qwen4 folder onto native Linux Btrfs since `/` has ~155 GiB free).
4. **Logs for Debugging:**
   - Latest Qwen4 voice/typed run: `~/.cache/waypilot/last_agent_run.log`
   - Service journals: `journalctl --user -u waypilot-hotkeys.service -u waypilot-overlay.service -u waypilot-pipewire.service -n 30 --no-pager`
   - Option B sidecar logs: `podman logs --tail 30 waypilot-npu-vision`
