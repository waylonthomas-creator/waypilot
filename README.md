# Waypilot

Fast local Wayland desktop & game co-pilot powered by **AMD XDNA 2 NPU vision** + **local LLM (Qwen4-35B-A3B on AMD Loom / Lemonade)** on Linux (KDE Plasma 6 Wayland).

## Verified Benchmarks (Strix Halo / Ryzen AI Max+ 395)

| Component | Measured Result | GPU Load |
|---|---|---|
| **Matched Host XRT `2.28.0`** (`xrt-smi validate`) | `73.0 µs` dispatch · `93,567 ops/s` — **PASSED** | 0% |
| **Option B — `yolov8n-320` on XDNA 2 NPU** | **`9.59 ms` min / `10.80 ms` p50 (`74.0 FPS`)** | 0% |
| **Option B — OmniParser v2 (`omniparser-icon-320`) on NPU** | **`26.62 ms` min / `28.65 ms` p50 (`25.9 FPS`)** | 0% |
| **Option B — OmniParser v2 (`omniparser-icon-640`) on NPU** | **`61.93 ms` min / `63.14 ms` p50 (`15.8 FPS`)** · 20 vs 0 boxes on 4K! | 0% |
| **Option A — FastFlowLM `minicpm-v-4.7:1b` on NPU** | **`0.66–0.82 s` TTFT / `~70 tok/s` decode** | 0% |
| **PipeWire `/dev/shm` Capture (`2560×1600` / `3840×2160`)** | **`3.43 ms` – `7.15 ms`** | ~0% |
| **Push-to-Talk ASR (`faster-whisper base.en`, Zen 5)** | **`25–160 ms`** | 0% |
| **Spoken Voice Replies (`piper-tts en_US-lessac-medium`, Zen 5)** | **`~74 ms` warm synthesis (`pw-play`)** | 0% |

## CLI Quick Start

```bash
waypilot config --init          # Create/inspect ~/.config/waypilot/config.toml
waypilot start                  # Start Option B NPU (640), PipeWire, agentd, HUD & hotkeys
waypilot status                 # Live status of NPU, Wayland services, CDP & Loom
waypilot ask "Click Chrome"     # Dry-run agent command (add --execute for live clicks)
waypilot chrome                 # Launch Chrome with CDP (127.0.0.1:9222) & persistent profile
waypilot workflow list          # List / run / delete saved reflex workflows (/run <macro>)
waypilot memory list            # View / set / forget persistent personal memory
waypilot say "Ready!"           # Test local CPU Piper TTS spoken reply
waypilot dev on                 # Live Developer Overlay: draw clickable NPU + OCR boxes on screen
waypilot dev watch              # Continuously refresh live clicking boxes on screen (Ctrl+C to stop)
waypilot mode option-a          # Switch NPU to Option A (FastFlowLM VLM)
waypilot mode option-b          # Switch NPU back to Option B (option_b_model in config.toml, default OmniParser v2 640)
waypilot mcp                    # Start MCP 2.x stdio server (36 tools)
waypilot doctor                 # Run full NPU / XRT / Loom hardware diagnostics
waypilot stop                   # Stop all Waypilot services and NPU runtimes
```

## Dry run

Set `live_execute = false` under `[control]` in `~/.config/waypilot/config.toml` to stop Waypilot acting for real. It applies to typed and voice commands, `--execute`, workflows, the MCP server, and `waypilot chrome`, and takes effect on the next action without a restart. (After turning it back to `true`, restart the MCP server.) The command bar's `LIVE EXEC` / `DRY-RUN` button and `--execute` only choose a mode while `live_execute = true`. If the config file cannot be read, Waypilot stays in dry run.

Dry run still looks at the screen, clipboard, and browser tabs, and still saves Waypilot's own memory and workflows.

Run the checks for this (no NPU, Wayland, or input devices needed):

```bash
pip install -e ".[test]"
pytest
```

## Global Hotkeys (Toshy macOS `⌃⌥` = Physical `Left Ctrl + Left Win`)

- **`⌃⌥Space`** — Type-to-Control floating command bar (`LIVE EXEC` / `DRY-RUN`, `/dev`, `/scan`, `/run <macro>`, `/workflows`, `/reset`)
- **Hold `⌃⌥V`** — Push-to-Talk Voice Control (auto-interrupts TTS, release `V` to transcribe & dispatch; replies spoken aloud)
- **`⌃⌥D`** — Toggle **Developer Overlay Mode** (draws live cyan NPU icon boxes + green OCR text boxes + red click dots + X/Y rulers directly on screen, 100% click-through)
- **`⌃⌥Esc`** — Instant Emergency Stop (<1 ms `/dev/uinput` lock + stops TTS & active task)
- **`⌃⌥R`** — Resume (`ARMED`)
- **`⌃⌥B`** — Bookmark last 45 s of PipeWire frames + keystrokes to `repro_bundles/`
- **`⌃⌥N`** — Toggle NPU mode (Option B ↔ Option A)

See [SETUP_SUMMARY.md](SETUP_SUMMARY.md) for full architecture, services, and operational notes.
