# How Visual Clicking Works in Waypilot

This guide visually walks through what happens from the moment you say **"click the search bar and type electronics"** until the mouse cursor moves and clicks on your KDE Wayland screen.

> This page covers the clicks that the language model decides. A request that names one clear thing on the screen, such as "click Export", is normally matched from the screen text and icons without the model. See the [architecture](ARCHITECTURE.md).

---

## 1. The Big Picture: 3 Action Tiers

Waypilot only falls back to **visual clicking** when faster direct hooks aren't available:

```mermaid
flowchart LR
    U["Your Command"] --> LLM["Qwen4-35B-A3B (Loom GPU)"]
    LLM --> T1["Tier 1: OS-Native (~15 ms)<br/>launch_app / open_url / focus_window"]
    LLM --> T2["Tier 2: Chrome CDP (~30 ms)<br/>browser_get_elements -> browser_fill / click"]
    LLM --> T3["Tier 3: Visual Clicking (~1 - 3 s)<br/>PipeWire -> XDNA 2 NPU -> Qwen4 -> /dev/uinput"]
```

- **"Open Chrome"** & **"Go to Facebook"** stay in **Tier 1** — zero screenshots, zero cursor math, ~15 ms.
- **Searching on Amazon** uses **Tier 2** *if* Chrome was launched with `waypilot chrome` (`127.0.0.1:9222`), or drops to **Tier 3 (Visual Clicking)** on a regular Chrome window.

---

## 2. Step-by-Step: Inside a Visual Click

```mermaid
sequenceDiagram
    participant Q as Qwen4 (Loom GPU)
    participant D as agent_daemon (CPU)
    participant PW as PipeWire (/dev/shm)
    participant NPU as XDNA 2 NPU (OmniParser 640)
    participant K as Linux /dev/uinput (KDE Wayland)

    Q->>D: 1. Call see_screen(region="full")
    D->>PW: 2. Read raw RGB frame (~3.4 ms)
    PW-->>D: 2560x1600 screen image
    D->>NPU: 3. Send frame over ZMQ (:5555)
    NPU-->>D: Bounding boxes + centers (~63 ms, 0% GPU)
    D->>D: 4. Draw cyan [id] boxes, red click dots & X ruler
    D-->>Q: Annotated JPEG + box coordinate list
    Q->>D: 5. Call click_element(id) OR click_xy(x, y)
    D->>K: 6. Map (x,y) -> ABS [0..32767], send BTN_LEFT (~5 ms)
    Note over D,PW: Wait 140 ms for UI reaction
    D->>PW: 7. Grab Frame #2 & compute frame_delta
    D-->>Q: Return screen_changed: true / false
```

### What Each Component Does

| Stage | Engine | Typical Speed | Exact Job |
|---|---|---|---|
| **1. Capture** | PipeWire daemon (`/dev/shm`) | `~3.4 ms` | Reads the live `2560×1600` desktop frame from shared RAM (falls back to `spectacle` ~250 ms if PipeWire isn't streaming). |
| **2. Icon Detection** | **AMD XDNA 2 NPU** (`omniparser-icon-640`) | `~63 ms` (0% GPU) | Finds clickable UI icons & buttons and returns exact pixel bounding boxes `(x1, y1, x2, y2)` and centers `(cx, cy)`. |
| **3. Set-of-Marks (SoM)** | CPU (`Pillow`) | `~15 ms` | Draws **cyan boxes**, **yellow `[id]` tags**, **red center dots**, and a **pixel ruler** on top of the screenshot so Qwen4 can *see* where every click center lands. |
| **4. Decision** | **Radeon 8060S GPU** (`Qwen4-35B-A3B`) | `0.8–2.5 s` | Looks at the annotated image and decides between `click_element(id)`, `zoom_region(x, y)`, or `click_xy(x, y)`. |
| **5. Virtual Click** | Linux `/dev/uinput` (`INPUT_PROP_DIRECT`) | `~5 ms` | Converts physical pixels `(x, y)` into normalized kernel coordinates `[0..32767]` and fires a real hardware-style click to KDE Wayland. |
| **6. Verification** | PipeWire + NumPy diff | `+140 ms` | Compares the frame before vs. 140 ms after the click (`frame_delta`) and reports `screen_changed: true/false` back to Qwen4. |

---

## 3. Why "Click Chrome Icon" Was Easy and "Click Amazon Search Bar" Was Hard

This was the design before the changes in section 5, and it explains why they were made.

```mermaid
flowchart TD
    S["see_screen() shows annotated image"] --> Q1{"Is there a cyan box [id]<br/>with a red dot ON the target?"}
    Q1 -- "Yes (icons, buttons, logos)" --> A1["click_element(id)<br/>Python looks up exact (cx, cy)<br/>DEAD-CENTER ACCURACY"]
    Q1 -- "Box is too tiny / crowded" --> A2["zoom_region(x, y, 640)<br/>4x sharp crop + X & Y rulers<br/>then click_element / click_xy"]
    Q1 -- "No box (wide white search bar)" --> A3["click_xy(x, y)<br/>Qwen4 must read rulers itself"]
    A3 --> P1["THE PROBLEM:<br/>see_screen only had a TOP X ruler<br/>(no LEFT Y ruler) -> Y was guessed"]
```

### The 3 bottlenecks on pages like Amazon at that time

1. **OmniParser v2 is an *icon* detector, not a *text-box* detector:** Buttons (`Go`, `Cart`, Chrome icon, Start logo) get clean cyan boxes `[id]` and exact red dots. Wide, flat white input bars (`Search Amazon...`) often get **no cyan box**, pushing Qwen4 into raw `click_xy(x, y)` guessing.
2. **Missing Left Y Ruler on `see_screen`:** `see_screen` drew pixel ticks across the **top (X)**, while only `zoom_region` drew **both X and Y rulers**. Without a Y ruler, Qwen4 frequently missed vertically on thin search bars.
3. **Thinking Token Budget (`max_tokens = 512`):** When Qwen4 thinks over an image with a long conversation history, it can exhaust 512 tokens inside its reasoning block before emitting the click tool call.

---

## 4. Coordinate Math on a Single `2560×1600` Monitor

Waypilot injects clicks via a virtual direct-input device (`/dev/uinput` with `INPUT_PROP_DIRECT`):

```text
abs_x = int(x * 32767 / 2560)
abs_y = int(y * 32767 / 1600)
```

On a single monitor, KDE Plasma 6 maps `[0..32767]` cleanly 1-to-1 across the entire `2560×1600` display (regardless of 1.75× HiDPI scaling), so an accurate `(x, y)` lands to the exact pixel.

---

## 5. The Fixes & Live Developer Overlay Mode

All 4 visual-clicking upgrades and Developer Overlay Mode are now **LIVE**:

- **Top X + Left Y Rulers & Subtle Grid** drawn on every `see_screen` image.
- **Parallel XDNA 2 NPU (`63 ms`) + Zen 5 `RapidOCR` (`~350 ms`)**: cyan boxes = NPU icons, green boxes = OCR text/search inputs (like `"Search Amazon"`), merged cleanly without duplicates.
- **Raised `max_tokens` (`1536`)** in `agent_daemon.py` & `qwen4_agent.py` so Qwen4 never runs out of reasoning budget mid-turn.
- **Auto-CDP Chrome launch (`[browser] auto_cdp_on_launch = true`)**: saying *"open Chrome"* → *"go to amazon.com"* automatically uses the CDP-enabled Chrome window (`127.0.0.1:9222`) for instant DOM clicking/typing.
- **Live Developer Overlay (`⌃⌥D`, `/dev`, `waypilot dev on|off|scan|watch`)**: renders the exact clickable cyan NPU + green OCR boxes, red click-center dots, yellow `[id]` tags, and edge X/Y rulers directly onto your real screen (100% click-through, and auto-hidden for 80 ms during capture to prevent feedback loops).

