<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/waypilot-logo-dark.png">
  <img src="assets/waypilot-logo.png" alt="Waypilot logo" width="140">
</picture>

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
waypilot mcp                    # Start MCP 2.x stdio server (39 tools)
waypilot doctor                 # Run full NPU / XRT / Loom hardware diagnostics
waypilot stop                   # Stop all Waypilot services and NPU runtimes
```

## Dry run

Set `live_execute = false` under `[control]` in `~/.config/waypilot/config.toml` to stop Waypilot acting for real. It applies to typed and voice commands, `--execute`, workflows, the MCP server, and `waypilot chrome`, and takes effect on the next action without a restart. (After turning it back to `true`, restart the MCP server.) The type box's `Live` / `Dry run` button and `--execute` only choose a mode while `live_execute = true`. If the config file cannot be read, Waypilot stays in dry run.

Dry run still looks at the screen, clipboard, and browser tabs, and still saves Waypilot's own memory and workflows.

Run the checks for this (no NPU, Wayland, or input devices needed):

```bash
pip install -e ".[test]"
pytest
```

## Two monitors

Waypilot watches one monitor at a time. Clicks, detection boxes and the overlay bar all go to that monitor, however each screen is scaled. If Waypilot cannot tell which monitor it is watching, it refuses to click.

When you ask it to click something by name, to scroll or to wait for words that are not on the watched monitor, it goes to the monitor with the window you are working in, and stays there. Say or type "switch to the other screen" to choose one yourself; it keeps to that until you work in another window. The first time, KDE asks what to share: tick each monitor once (a double-click shares only that one), leave "Share full Workspace" unticked, and keep "Allow the application to do this without asking next time" ticked. Later switches then need no prompt. If you cancel the prompt, Waypilot keeps the monitor it had.

## The bar

One small bar shows what Waypilot is doing, its answers and questions, and the type box. It sits above the KDE panel, and nothing is on screen while Waypilot is idle. Drag it by the logo to move it; the place is remembered. Clicks pass through the rest of the bar, except while you type or answer a yes or no question. Problems and questions stay until you dismiss them, answer them or give a new command. If Waypilot asks about a spot on the screen, an amber light glides from the logo to it, and an amber ring marks it for up to 20 seconds, until you answer. While Emergency Stop is on, the bar is red.

The ring around the logo moves with your voice while Waypilot listens, a light travels around it while Waypilot works, and it glows once when an answer arrives. Otherwise it is still.

For each click, a light glides from the logo to the spot, where a ring closes on it. The ring is dashed in a dry run. Clicks in quick succession hop from spot to spot. If the bar is hidden, for example when another program uses Waypilot, only the ring shows. Clicks never wait for this.

The ring around the logo and the gliding light stay still if animations are off in KDE, or if the bar could not be hidden from screen recordings.

On Plasma 6.6 or newer, the overlay asks KWin to leave it out of screen recordings, so Waypilot does not read its own bar.

## Limits per command

Under `[llm]` in `config.toml`: `max_seconds` (60) ends a command that takes too long, `max_tokens` (1024) limits each AI reply, and `thinking = true` lets the model reason at length before each step, which is much slower.

## Voice

Hold the voice hotkey, wait for `Listening`, speak, then let go. Settings under `[voice]` in `config.toml` (restart Waypilot after a change):

- `whisper_model`: `base.en` by default. `small.en` is slower and usually more accurate, and is downloaded on first use. If a model cannot be loaded, Waypilot uses `base.en`.
- `vocabulary`: extra names to listen for, separated by commas, such as `"Blender, Obsidian"`.
- `mic_target`: a PipeWire source name, if the default microphone is the wrong one.

If Waypilot says the microphone is too loud, lower its input volume in System Settings first: no speech model can repair distorted sound.

Exact commands such as "set brightness to 50 percent", "volume up by 10" and "open Dolphin" run without the language model, so they are faster. Any extra word sends the request to the model.

Brightness and volume change only if the request names them, and a spoken request to raise the volume by more than 25 points needs a yes. The reply gives the old and new value. Before it closes a window or tab in an app that you did not name, the built-in assistant tells you which window is in front and asks.

Speech that is silent, unclear or impossibly long for the clip is not acted on. `journalctl --user -u waypilot-hotkeys` shows the level, clipping and confidence of each recording.

## Privacy and reset

- `waypilot reset` and `/reset` clear the conversation, pending questions and correction targets. Saved facts and workflows remain. Switching between simulated and live requests or stopping and resuming also discards prior conversation context. If a tab title changes before a close confirmation, Waypilot asks again. Tabs with identical visible titles in the same window can still look alike.
- New agent run logs keep timing, mode, source, turn count and status. The CLI can still display a detailed trace. Use `waypilot ask -` to read a request from standard input. Older logs and exported bundles may contain private data and are not erased by reset.
- Screen buffers, overlay messages and speech files are written with owner-only access. Other programs running under the same account may still read them. Spoken responses use temporary files removed after playback. The explicit `waypilot say` command keeps its output WAV.
- The rolling desktop bookmark still contains screenshots, including any text visible on screen. It no longer records physical keystrokes. Treat exported bundles as sensitive. Dry run still permits observation.

**Tracing, for testing.** The normal log holds only times and results. `waypilot trace on` also writes down everything that was heard, typed and done, to `~/.cache/waypilot/trace.log`, which only your account can read. It is off by default and needs no restart. `waypilot trace off` stops it, `waypilot trace clear` deletes what was written, and `waypilot status` says when it is on.

## Continuous listening preview

Set `shortcut_mode = "toggle"` in the existing `[voice]` section of `config.toml` and restart Waypilot to opt in. The default is `"hold"`. Each launch starts with the preview off.

1. Tap **Ctrl+Win+V** once. Wait for **Preview · Listening**. The microphone stays on across pauses and unrelated commands. No wake phrase is needed.
2. Try “volume thirty”, “a little lower”, then “open Konsole”. The bar previews recognized settings, relative changes and known app names. A short follow-up can refer to the most recent accepted app or setting for eight seconds. No commands run from this preview, even in Live mode. Typed commands and the usual push-to-talk path have their own execution settings.
3. Tap the shortcut again, click **Mute mic**, press the Copilot key or say “stop listening”. Use the button or shortcut if speech is unclear. While preview is off, the Copilot key still supports tap to type and hold to talk.

| Say | Preview |
| --- | --- |
| “Volume sixty, actually thirty” | Volume 30% |
| “Same for brightness” | Brightness 30% |
| “Down by ten” | Brightness −10 points |
| “Open Chrome” then “Firefox instead” | Open Firefox |
| “Stop” or “cancel that” | Clear the preview and keep listening. Other tasks continue. |

Only one choice stays in memory. Rejected chatter doesn't extend its lifetime. Speaking again while recognition is pending supersedes that result and clears the previous subject. Repeat the full command if a correction arrives before the first preview appears. Waypilot discards microphone audio during its own speech playback and briefly afterward to reduce echoes. Use the shortcut or mute button during playback.

The local recognizer can hear nearby conversations and speaker audio. It filters uncertain audio and checks for complete commands, but cannot identify the speaker. A TV saying an exact command can still produce a preview. It processes short segments in memory. This path never sends speech to the agent, starts screen analysis or writes a recording. The existing desktop replay feature operates separately. An utterance ends after about 400 ms of quiet. Long uninterrupted sound is discarded after 15 seconds. Under load, the newest waiting phrase replaces the previous one.

The HUD must be running and KDE must report an unlocked session before the stream opens. Emergency Stop, a lost keyboard, a missing indicator, screen lock, suspend or loss of the audio stream ends preview. Start it deliberately again after recovery.

## Speed

These actions apply to regular commands outside continuous preview.

- **It starts while you talk.** "Open Chrome and ..." opens Chrome before you finish the sentence. Only opening or switching to a known app starts early, and only after two readings of your voice agree. Everything else waits until you let go. Turn it off with `act_while_talking = false` under `[voice]`.
- **Several steps in one sentence.** "Open Dolphin and go to youtube.com and scroll down" runs step by step, without the language model wherever each step is an exact command: apps, websites, "search YouTube for ...", scrolling, tabs, single keys and "type ...". The model gets only what is left.
- **Corrections.** Say "no, I meant Firefox" or "no, the other one".
- **"Type hello and press enter" works in one go.** When you say it, the bar first shows what it heard and which app gets the text, for two seconds (longer for long text) and then types and sends it. To stop it, say "cancel" or any other short phrase, press Esc or the talk key, or click the ×. If the microphone does not work, or it hears other speech (a television, for example), it asks before sending. The microphone is on during those seconds, without any key, only to hear that. Esc also reaches the app in front. Typed commands run at once. In a terminal, where Enter runs a command, it always asks first.
- **It can wait for something on the screen.** "Wait until Uploading is gone and click Publish", "when Save appears, click it", "click Next once it shows up". Name words that can be read there; it watches only the screen that it already sees. A new command or Emergency Stop ends the wait, and it gives up after 10 minutes. If the words were never there, or another window came to the front before keys or typing, it stops and says so. In a dry run it waits for real only if no earlier step of the sentence was simulated.
- **Your hands come first.** While you move the mouse, Waypilot waits, then goes on. If the screen changed in between, it does not click. It never presses keys after such a pause.
- **The screen is read while you speak**, and afterwards only the parts that changed are read again. Nothing is read while Waypilot is idle.

`waypilot race` times the same five tasks by hand and by voice. `scripts/measure_listen_ahead.py` checks with synthetic speech how early a step starts.

## Global Hotkeys (Toshy macOS `⌃⌥` = Physical `Left Ctrl + Left Win`)

- **Copilot key** — The main shortcut: hold it to talk and release it to send, or tap it to open the type box
- **`⌃⌥Space`** — Open or close the type box (`Live` / `Dry run`, `/dev`, `/scan`, `/run <macro>`, `/workflows`, `/reset`)
- **`⌃⌥V`** — Tap in toggle mode for continuous preview. By default, hold for push-to-talk (auto-interrupts TTS, release `V` to transcribe & dispatch; replies spoken aloud)
- **`⌃⌥D`** — Toggle **Developer Overlay Mode** (draws live cyan NPU icon boxes + green OCR text boxes + red click dots + X/Y rulers directly on screen, 100% click-through)
- **`⌃⌥Esc`** — Instant Emergency Stop: interrupts drags, typing and held keys, and blocks app, link and Chrome actions. Stays on across a restart until you resume
- **`⌃⌥U`** — Resume (`ARMED`)
- **`⌃⌥B`** — Bookmark last 45 s of PipeWire frames to `repro_bundles/`
- **`⌃⌥N`** — Toggle NPU mode (Option B ↔ Option A)

See [SETUP_SUMMARY.md](SETUP_SUMMARY.md) for full architecture, services, and operational notes.
