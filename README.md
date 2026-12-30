<p align="center">
  <img src="assets/banner.webp" alt="Waypilot. Say it, and your desktop does it. A voice copilot for Linux that runs on your own machine." width="100%">
</p>

<p align="center">
  <a href="https://github.com/waylonthomas-creator/waypilot/actions/workflows/tests.yml"><img src="https://github.com/waylonthomas-creator/waypilot/actions/workflows/tests.yml/badge.svg?branch=main" alt="Test status"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white" alt="Python 3.11 or newer">
  <img src="https://img.shields.io/badge/KDE_Plasma_6-Wayland-1D99F3?logo=kde&logoColor=white" alt="KDE Plasma 6 on Wayland">
  <img src="https://img.shields.io/badge/AMD-XDNA_2_NPU-ED1C24?logo=amd&logoColor=white" alt="AMD XDNA 2 NPU">
</p>

<p align="center">
  <a href="#what-you-can-say">What you can say</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#under-the-hood">Under the hood</a> ·
  <a href="#measured-speed">Speed</a> ·
  <a href="#getting-started">Getting started</a> ·
  <a href="docs/GUIDE.md">User guide</a>
</p>

Waypilot turns spoken or typed requests into real actions across your apps: opening, clicking, typing, scrolling and switching windows. Speech recognition, screen reading and the language model all run locally, so your voice and your screen are not sent to a cloud AI service.

<p align="center">
  <img src="assets/click-demo.gif" alt="A light glides from the Waypilot bar to each thing it clicks, and a ring closes on the spot" width="800">
  <br>
  <sub>Waypilot's bar and click effect, drawn on a sample page.</sub>
</p>

## What you can say

| Say | What happens |
|---|---|
| "Open Dolphin and go to youtube.com and scroll down" | Runs the steps in order. Each one is an exact command, so the language model isn't needed. |
| "Click Export" | Finds the word or icon on the screen and clicks it. If several match, it asks which one. |
| "Type hello and press enter" | Shows what it heard for two seconds so that you can cancel, then types and sends it. |
| "Wait until Uploading is gone and click Publish" | Watches the screen, then clicks. |
| "No, I meant Firefox" | Corrects the last request. |

**It starts before you finish talking.** Known apps open while you are still mid-sentence. Everything else waits for the whole request.

## Built to be safe

- **Emergency Stop.** One shortcut stops everything, and it stays stopped across restarts until you resume.
- **Dry run.** One setting makes Waypilot show what it would do without clicking or typing.
- **Your hands come first.** If you move the mouse, Waypilot waits. If the screen changed meanwhile, it does not click.
- **It asks when unsure.** It checks before closing a window you did not name, or pressing Enter in a terminal.

<p align="center">
  <img src="assets/bar-states.png" alt="The Waypilot bar while listening, answering, asking a question and stopped" width="620">
  <br>
  <sub>One small bar for everything. It disappears when Waypilot is idle.</sub>
</p>

## How it works

Each processor does the job it suits best, and the language model is only used when a faster path can't handle the request.

```mermaid
flowchart LR
    V["Voice or text"] --> S["Speech to text<br/>CPU"]
    S --> E{"Exact<br/>command?"}
    E -- yes --> A["Act<br/>mouse, keyboard, apps"]
    E -- no --> C{"Names something<br/>on screen?"}
    C -- yes --> F["Find it<br/>icons on NPU, text on CPU"]
    F --> A
    C -- no --> L["Language model<br/>GPU"]
    L --> A
```

Safety checks sit in front of the actions, whichever path a request takes. Waypilot is also an [MCP](https://modelcontextprotocol.io) server, so other AI assistants can use its desktop tools under the same dry run and Emergency Stop.

More detail: [architecture](docs/ARCHITECTURE.md) · [how clicking by sight works](docs/VISUAL_CLICKING.md)

## Under the hood

**Three processors, no cloud.** Each model runs where it fits, so listening and looking don't compete with the language model for the GPU.

| Job | Model or tool | Runs on |
|---|---|---|
| Understand speech | faster-whisper `base.en` | Zen 5 CPU |
| Find icons and buttons | OmniParser v2, compiled for the NPU | XDNA 2 NPU |
| Read text on screen | RapidOCR | Zen 5 CPU |
| Reason about open-ended requests | Qwen4-35B-A3B, 4-bit, through Lemonade and Loom | Radeon 8060S GPU |
| Speak replies | Piper, about 74 ms once warm | Zen 5 CPU |

**Some of the problems it solves**

- **Acting mid-sentence, safely.** While you hold the key, the speech model rereads the recording about three times a second. An app opens early only if two readings in a row agree and the sentence clearly continues, so "open Chrome settings" doesn't open the wrong thing.
- **Reading only what changed.** Reading a whole screen takes about a second. Waypilot compares frames pixel by pixel and reads only the parts that differ. A stored result is reused only where the picture is identical.
- **Fast frames on Wayland.** A PipeWire stream is decoded once and shared through memory in `/dev/shm`. That takes 3 to 7 ms, compared with about 215 ms for launching a screenshot tool.
- **Pixels to pointer on mixed screens.** KDE stretches a virtual pointer over the whole desktop, while a captured frame shows one monitor in physical pixels. Waypilot converts between the two for any mix of scaling, and refuses to click if it can't tell which monitor it sees.
- **Fitting a model to the NPU.** The NPU runtime needs at least two object classes, but OmniParser has one. The export adds a second class that can never win, so the detections stay the same and no extra operations are needed.
- **Not reading its own interface.** On Plasma 6.6 and newer, the bar asks KDE to leave it out of screen capture.
- **Guards in code, not in prompts.** Checks on clicks, closing windows, volume and brightness are ordinary Python. A wrong guess from the model still has to get past them.

It's about 14,500 lines of Python, with more than 1,100 automated tests and 39 tools for other AI assistants over MCP.

## Measured speed

Measured on an ASUS ROG Flow Z13 with a Ryzen AI Max+ 395 and 64 GB of memory.

| Step | Time | Runs on |
|---|---|---|
| Capture the screen | 3 to 7 ms | CPU |
| Find icons (OmniParser v2, 640 px) | 63 ms | NPU |
| Find icons (OmniParser v2, 320 px) | 29 ms | NPU |
| Turn speech into text | about 0.12 s | CPU |
| Run an exact command | 0.2 to 0.3 s | CPU |
| Click something by name | about 1.2 s | NPU and CPU |
| Handle an open-ended request (Qwen4-35B) | 2 to 13 s | GPU |

## Project status

Waypilot is a working prototype, built for and tested on one machine. Most testing still happens in dry run. Current work is on making harder clicks more accurate and proving voice control on two monitors. The long-term goal is to be faster than a person with a mouse and keyboard.

The automated tests cover the logic without needing the special hardware.

## Getting started

You need Linux with KDE Plasma 6 on Wayland, an AMD XDNA 2 NPU, and a local model server such as [Lemonade](https://lemonade-server.ai). The setup scripts are written for Arch-based systems, and setup is still hands-on.

```bash
git clone https://github.com/waylonthomas-creator/waypilot.git
cd waypilot
python3.12 -m venv .venv
.venv/bin/pip install -e ".[export]"
./scripts/install_host_deps.sh             # NPU runtime and input tools (asks for sudo)
.venv/bin/python scripts/export_models.py  # icon detection models
.venv/bin/waypilot config --init           # creates ~/.config/waypilot/config.toml
```

> [!IMPORTANT]
> Real actions are on by default. Set `live_execute = false` in the config file to try Waypilot in dry run first.

```bash
.venv/bin/waypilot start
.venv/bin/waypilot ask "open Dolphin"
```

Hold the **Copilot key** to talk, or tap it to type. **Left Ctrl + Left Win + Esc** is Emergency Stop. The [user guide](docs/GUIDE.md) covers every command, setting and shortcut.

### Run the tests

```bash
.venv/bin/pip install -e ".[test]"
.venv/bin/python -m pytest -q
```
