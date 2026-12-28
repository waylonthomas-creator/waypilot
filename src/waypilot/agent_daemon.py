#!/usr/bin/env python3
"""Persistent Warm Waypilot Agent Daemon (`waypilot-agentd`).

Runs over Unix socket `/run/user/<uid>/waypilot-agentd.sock` and keeps:
  - One warm ThreeSpeedOperator (PipeWire /dev/shm + XDNA 2 NPU ZMQ + uinput)
  - One warm httpx.Client connected to Loom / Lemonade Qwen4-35B-A3B
  - Rolling multi-turn conversation memory (warm KV cache + old image pruning)
  - Instant cancellation/interruption whenever a new voice/typed command or E-STOP arrives
  - Post-action frame_delta verification so Qwen4 detects missed clicks immediately
"""
from __future__ import annotations

import json
import os
import re
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image

from waypilot import action_check, click_target, corrections, quick_commands, screen_guard, sending, steps, timeline, trace, waiting
from waypilot.bar_view import ANSWER, PROBLEM, QUESTION, answer_seconds
from waypilot.browser_cdp import (
    browser_click,
    browser_fill,
    browser_get_elements,
    browser_list_tabs,
    browser_navigate,
    browser_read_page,
    browser_switch_tab,
    tab_in_window,
)
from waypilot.capture import compute_frame_delta
from waypilot.close_guard import CloseGuard, front_window_keys
from waypilot.config import live_execution_allowed, load_config
from waypilot.control_bus import (
    end_countdown,
    is_dev_overlay_enabled,
    is_emergency_stopped,
    publish_dev_boxes,
    publish_toast,
    read_control,
    read_overlay,
    set_dev_overlay,
    start_countdown,
)
from waypilot.cross_finder import find_crosses
from waypilot.desktop_ops import (
    APP_ALIASES,
    _scan_desktop_entries,
    focus_window,
    get_active_window,
    get_volume,
    get_window_context_line,
    launch_app,
    list_windows,
    open_url,
    set_level,
    wrong_window,
)
from waypilot.flm_vision_client import FlmVisionClient
from waypilot.frame_finder import boxes_beside, icon_middle, is_framed
from waypilot.hands import Hands
from waypilot.level_guard import LevelGuard
from waypilot.private_files import private_stream, private_text
from waypilot.memory_store import find_recent_files, forget_fact, format_memory_context, read_clipboard, remember_fact
from waypilot.monitors import switch_monitor
from waypilot.qwen4_agent import _render_som_image, _render_zoom_image, _to_bool, make_screen_map
from waypilot.reflex_engine import REFLEX_STEP_FIELDS, ThreeSpeedOperator, check_reflex_steps
from waypilot.screen_layout import find_output, get_outputs, read_stream_frame
from waypilot.system_info import system_info
from waypilot.voice_tts import LocalVoiceTTS
from waypilot.workflows import delete_workflow, list_workflows, run_workflow, save_workflow
from waypilot.xdna_vision_client import ScreenElement

SOCKET_PATH = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "waypilot-agentd.sock"
LOG_FILE = Path.home() / ".cache" / "waypilot" / "last_agent_run.log"
HISTORY_LOG_FILE = LOG_FILE.with_name("agent_history.log")
HISTORY_LOG_MAX_BYTES = 1_000_000

# Actions after which the numbers and positions seen before are still right.
_WEB_APP = re.compile(r"^(?:chrome|chromium|msedge|brave|vivaldi)-[a-p]{32}-")  # a website that a browser installed as an app
NOT_ON_SCREEN = {"set_level", "remember_fact", "forget_fact", "save_workflow", "delete_workflow"}

# Tools that move the pointer or press keys, and so must wait while the user has the mouse.
HANDS_ON = {"click_element", "click_xy", "drag", "scroll", "hold_key", "paste_text", "type_text", "run_reflex_procedure"}
_WRITES = {"paste_text", "type_text", "browser_fill", "run_reflex_procedure"}  # what a countdown comes before
_RUN_IT = re.compile(r"^\W*(?:yes|yeah|yep|yup|sure|ok|okay|go ahead|do it|run it)(?:[\s,]+(?:please|do it|go ahead|run it))?\W*$", re.I)
FRONT_CHECK_S = 0.2  # how often a countdown looks whether the same window is in front
APP_START_S = 10.0  # how long the next step waits for an app or page to come to the front
SETTLED_S = 0.35  # a page has loaded when nothing has changed for this long
SETTLE_LIMIT_S = 4.0
DRY_WAIT_S = 15.0

LLM_ATTEMPTS = 3
LLM_SLOW_SECONDS = 6.0  # after this, say that the model is still busy
LOOK_EXPIRES_SECONDS = 10.0  # after a longer wait, check that the screen is still the one that was looked at
LLM_RESTART_SECONDS = 15.0  # how long to wait for a model server that crashed or restarts
RETRY_STATUS = {500, 502, 503}  # Lemonade answers 500 when the model writes a malformed tool call
SERVER_CRASHED = re.compile(r"data_loss|page fault|gpu|terminated|connection|disconnected|not (ready|loaded|running)|loading", re.I)

DRY_RUN_NOTE = (
    "[Mode] DRY RUN: tools only report what they would do. Nothing opens, clicks or types. "
    "Say what you would do, and never say that it happened. Only switch_monitor, remember_fact and "
    "forget_fact really work now: say that those were done."
)
VOICE_NOTE = (
    "[Voice] This request was transcribed from speech, so words can be misheard. Prefer the reading that "
    "matches an app, window or saved workflow name. If it still makes no sense, ask instead of acting."
)


def _spoken_time(seconds: float) -> str:
    return f"{seconds / 60:.0f} minutes" if seconds >= 120 else f"{seconds:.0f} seconds"


class OutOfTime(Exception):
    """The request used up the time allowed for one command."""


class Cancelled(Exception):
    """The user stopped this request or replaced it with a newer one."""


class NotSent(Cancelled):
    """The user cancelled during the countdown, before anything was typed. The text says so, or is empty."""


AGENT_SYSTEM_PROMPT = """You are Waypilot, a fast, smooth local Linux KDE desktop co-pilot on Qwen4-35B-A3B.

Choose the fastest tool for each job:
1. OS-NATIVE REFLEX FIRST (5-50 ms — prefer over clicking icons!):
   - Open an app -> `launch_app(query="chrome" | "files" | "terminal" | "settings" | ...)`
   - Switch to an open app -> check the auto-injected `[Desktop Context]` (or call `list_windows()`) and call `focus_window(query=...)`
   - Open a website -> `open_url(url="https://...")`
   - Enter text / URLs / symbols -> `paste_text(text="...", window="chrome")` (terminal-aware: Ctrl+Shift+V in Konsole/terminals, Ctrl+V in GUI apps!)
   - Typing always needs `window=` naming the app that should receive it. If it is refused, call `focus_window` first. Never type a shell command unless a terminal is the named window.
   - Screen brightness or sound volume -> `set_level(setting="brightness" | "volume", percent=50)` or `change=-10` ("down by 10" is change=-10, "down to 10" is percent=10). Never use a terminal for these. If it is refused, ask the user as it says.
   - Processes, CPU, memory, disk space, battery or power profile -> `system_info()` (it cannot change them). Never look for these on the screen.
   - See or use the other monitor -> `switch_monitor(monitor="other" | "built-in" | "HDMI-A-1")`, only if the user asks for another screen. If it says that KDE is asking the user, tell them and stop.
   - Scroll a page -> `scroll(clicks=-5)` (negative = down, positive = up)
   - Drag/drop -> `drag(x1, y1, x2, y2)`
   - Shortcuts -> `hold_key(key="enter" | "esc" | "ctrl+l" | "ctrl+t" | "super" | ...)`
2. CHROME DOM BRIDGE (CDP on 127.0.0.1:9222 — zero vision needed when available!):
   - For browser tab switching, clicking web links/buttons, filling forms, or reading articles -> try `browser_list_tabs`, `browser_switch_tab`, `browser_navigate`, `browser_get_elements` -> `browser_click`/`browser_fill`, or `browser_read_page`.
   - If a `browser_*` tool returns `cdp_available: false`, smoothly fall back to `open_url` / `focus_window("chrome")` / `see_screen` without complaining.
3. CONTEXT, CLIPBOARD, FILES & MEMORY:
   - Check what the user copied -> `read_clipboard()`
   - Find recent files -> `find_recent_files(folder="Downloads" | "Desktop" | "Documents" | "Projects", pattern="*")`
   - Persist preferences/paths/facts across restarts -> `remember_fact(key, value)` / `forget_fact(key)` (auto-injected in `[User Memory]`).
4. SAVED REFLEX WORKFLOWS (MACROS):
   - When the user asks to save or run a repeatable routine -> `save_workflow(name, description, steps)` / `list_workflows()` / `run_workflow(name)` / `delete_workflow(name)`.
5. VISUAL CLICKING (PipeWire ~3 ms + XDNA 2 NPU OmniParser 640 + parallel RapidOCR):
   - Call `see_screen(region="full" | "top" | "taskbar" | "left_sidebar")`. It returns an annotated image with **cyan NPU icon boxes**, **green OCR text/search-bar boxes** (e.g. `"Search Amazon"`), **red click-center dots**, AND **both Top X & Left Y pixel rulers + faint grid**.
   - Every click needs a fresh `see_screen` (or `browser_get_elements` for `browser_click`) in the same request; numbers from earlier requests are refused. If several things fit equally well, ask which one. If nothing fits, say so and do not click something else.
   - Prefer `click_element(id)` whenever a cyan or green box's red dot sits on your target; otherwise read exact X from the top ruler and Y from the left ruler and call `click_xy(x, y)`.
   - For **tiny links, checkboxes, or dense buttons** -> call `zoom_region(x, y, size=640)` for a sharp 1:1 crop with X & Y rulers.
6. VERIFY & ADAPT:
   - To wait for something (a download, a page, a button) -> `wait_for_text(text="Complete")`, or `gone=true` for words such as "Uploading" that go away. Use words that stand on the screen, and never call see_screen again and again instead.
   - Actions return `screen_changed` (`frame_delta`). If an action had `screen_changed: false` or "unclear" when you expected a reaction, call `see_screen` once. Click again only if the picture shows that the click did not work.
7. DO ONLY WHAT WAS ASKED: decide quickly, and do not try unrelated tools. If no tool can do the request, say so at once.
8. Keep final responses concise (1-2 short natural sentences — voice commands may be spoken aloud) and stop as soon as the goal is done."""

DAEMON_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "switch_monitor",
            "description": "Choose which monitor see_screen and clicks cover. Only when the user asks for another screen.",
            "parameters": {
                "type": "object",
                "properties": {"monitor": {"type": "string", "description": "'other', 'built-in', or a name such as 'HDMI-A-1'"}},
                "required": ["monitor"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_level",
            "description": "Set screen brightness or sound volume. Give percent for a level, or change for a step up or down.",
            "parameters": {
                "type": "object",
                "properties": {
                    "setting": {"type": "string", "enum": ["brightness", "volume"]},
                    "percent": {"type": "integer"},
                    "change": {"type": "integer", "description": "e.g. -10 for a bit lower"},
                    "monitor": {"type": "string", "description": "Brightness only: 'built-in', 'HDMI' or 'all', if the user names a screen. Omit it for the watched screen."},
                },
                "required": ["setting"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "system_info",
            "description": "Read process count, CPU, memory, disk space, battery and power profile, with the busiest and largest programs.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "launch_app",
            "description": "Launch a Linux app directly by name (e.g. 'chrome', 'files', 'terminal', 'settings', 'lemonade', 'firefox') in ~15 ms without clicking icons.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_windows",
            "description": "List all currently open KDE desktop windows with title, app class, active, and minimized flags.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "focus_window",
            "description": "Bring an already-open KDE window to the front by title or app name (e.g. 'chrome', 'dolphin', 'konsole', 'antigravity').",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url",
            "description": "Open a web URL or local path immediately in the default browser/handler.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "see_screen",
            "description": "Fast visual capture via PipeWire (~3 ms) + XDNA 2 NPU OmniParser 640 (cyan icon boxes) + parallel RapidOCR (green text/search-bar boxes) + red click dots + Top X & Left Y pixel rulers + grid. Use region='top' for search/address bars, 'taskbar' for bottom panel icons, 'left_sidebar' for sidebars, or 'full' for the whole screen.",
            "parameters": {
                "type": "object",
                "properties": {
                    "region": {"type": "string", "enum": ["full", "taskbar", "top", "left_sidebar"], "default": "full"},
                    "include_ocr": {"type": "boolean", "default": True},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "wait_for_text",
            "description": "Wait until these words can be read on the screen, or with gone=true until they are gone. Look again before you click.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "A few words exactly as they stand on the screen"},
                    "gone": {"type": "boolean", "default": False},
                    "timeout_s": {"type": "number", "default": 120, "description": "At most 600"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "zoom_region",
            "description": "2-stage precision zoom: crops a size x size square centered at (x, y), runs 4x-res XDNA 2 NPU OmniParser (~28 ms), and returns a razor-sharp image with numbered boxes [id] and full-screen X/Y rulers. Ideal for tiny buttons, links, or checkboxes anywhere on screen.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "size": {"type": "integer", "default": 640},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_screen_state",
            "description": "Text-only observation (AT-SPI2 + XDNA 2 NPU boxes + optional slow OCR). Set include_ocr=false for ~35 ms speed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "diff_only": {"type": "boolean", "default": False},
                    "include_ocr": {"type": "boolean", "default": False},
                    "active_window": {"type": "boolean", "default": False},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "click_element",
            "description": "Click the center of an element ID from the latest see_screen() or get_screen_state(). Returns screen_changed verification.",
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "integer"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                    "double": {"type": "boolean", "default": False},
                },
                "required": ["element_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "click_xy",
            "description": "Click exact physical screen coordinates (x, y) matching the full_screen dimensions reported by see_screen/zoom_region. Returns screen_changed verification.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                    "double": {"type": "boolean", "default": False},
                    "label": {"type": "string", "default": ""},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scroll",
            "description": "Scroll mouse wheel (+clicks = scroll up, -clicks = scroll down). Optionally move cursor to (x, y) first.",
            "parameters": {
                "type": "object",
                "properties": {
                    "clicks": {"type": "integer", "description": "Positive = up, negative = down (e.g. -5)"},
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                },
                "required": ["clicks"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "drag",
            "description": "Smooth mouse drag from (x1, y1) to (x2, y2).",
            "parameters": {
                "type": "object",
                "properties": {
                    "x1": {"type": "integer"},
                    "y1": {"type": "integer"},
                    "x2": {"type": "integer"},
                    "y2": {"type": "integer"},
                    "duration_ms": {"type": "integer", "default": 260},
                },
                "required": ["x1", "y1", "x2", "y2"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "paste_text",
            "description": "Instantly paste text (including URLs, symbols, Unicode, multi-word queries) via KDE clipboard + Ctrl+V.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "window": {"type": "string", "description": "App or title of the window that must be active, e.g. 'konsole'"},
                    "press_enter": {"type": "boolean", "default": False},
                },
                "required": ["text", "window"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": "Type ASCII text character-by-character into the focused field (use paste_text for faster input).",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "window": {"type": "string", "description": "App or title of the window that must be active, e.g. 'konsole'"},
                },
                "required": ["text", "window"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "hold_key",
            "description": "Press a key or '+' combo (e.g. 'enter', 'esc', 'tab', 'super', 'ctrl+l', 'ctrl+t', 'alt+f4', 'w').",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "hold_ms": {"type": "integer", "default": 60},
                },
                "required": ["key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_screen_flm",
            "description": "Ask Option A FastFlowLM NPU VLM (when active) to inspect the screen or an element.",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "element_id": {"type": "integer"},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_reflex_procedure",
            "description": "Run several steps without a model call for each. Fields per op: wait_ms(ms), hold_key(key, hold_ms), click_label(contains), click_xy(x, y), move_rel(dx, dy), type(text, window). It cannot open or focus apps.",
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {"op": {"type": "string", "enum": list(REFLEX_STEP_FIELDS)}},
                            "required": ["op"],
                        },
                    },
                    "max_iterations": {"type": "integer", "default": 1},
                },
                "required": ["steps"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_repro_bundle",
            "description": "Dump the rolling 45s frame/input debug ring buffer to disk.",
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string", "default": "bug_capture"}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_list_tabs",
            "description": "List open Chrome tabs via CDP (127.0.0.1:9222) with idx, title, and URL.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_switch_tab",
            "description": "Activate a Chrome tab by 1-based index, title substring, or URL substring via CDP.",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_navigate",
            "description": "Navigate the active (or specified) Chrome tab to a URL via CDP, or open a new tab.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "tab_query": {"type": "string"},
                    "new_tab": {"type": "boolean", "default": False},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_get_elements",
            "description": "Extract clickable DOM links, buttons, and inputs from Chrome via CDP, returning numbered IDs for browser_click/browser_fill.",
            "parameters": {
                "type": "object",
                "properties": {
                    "filter_text": {"type": "string", "default": ""},
                    "limit": {"type": "integer", "default": 60},
                    "tab_query": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_click",
            "description": "Click a DOM element ID returned by browser_get_elements() via CDP.",
            "parameters": {
                "type": "object",
                "properties": {
                    "wp_id": {"type": "integer"},
                    "tab_query": {"type": "string"},
                },
                "required": ["wp_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_fill",
            "description": "Fill an input/textarea DOM element ID from browser_get_elements() via CDP.",
            "parameters": {
                "type": "object",
                "properties": {
                    "wp_id": {"type": "integer"},
                    "text": {"type": "string"},
                    "press_enter": {"type": "boolean", "default": False},
                    "tab_query": {"type": "string"},
                },
                "required": ["wp_id", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browser_read_page",
            "description": "Read visible page text (title, URL, innerText) from Chrome via CDP without OCR.",
            "parameters": {
                "type": "object",
                "properties": {
                    "max_chars": {"type": "integer", "default": 4000},
                    "tab_query": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_clipboard",
            "description": "Read the user's current KDE / Wayland clipboard text.",
            "parameters": {
                "type": "object",
                "properties": {"max_chars": {"type": "integer", "default": 4000}},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_recent_files",
            "description": "List recently modified files in a folder ('Downloads', 'Desktop', 'Documents', 'Projects', 'Home', or an explicit path).",
            "parameters": {
                "type": "object",
                "properties": {
                    "folder": {"type": "string", "default": "Downloads"},
                    "pattern": {"type": "string", "default": "*"},
                    "limit": {"type": "integer", "default": 10},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "remember_fact",
            "description": "Save a persistent user preference, path, or fact into ~/.config/waypilot/memory.json.",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "value": {"type": "string"},
                },
                "required": ["key", "value"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "forget_fact",
            "description": "Remove a saved key from persistent personal memory.",
            "parameters": {
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_workflow",
            "description": "Save a named reflex macro (list of steps with op: launch_app, focus_window, open_url, paste_text, type_text, hold_key, scroll, click_xy, drag, wait_ms, browser_navigate, browser_switch_tab, toast).",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "description": {"type": "string", "default": ""},
                    "steps": {"type": "array", "items": {"type": "object"}},
                },
                "required": ["name", "steps"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_workflows",
            "description": "List all saved reflex workflows/macros.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_workflow",
            "description": "Execute a saved reflex workflow/macro by name at native speed without LLM turns.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_workflow",
            "description": "Delete a saved reflex workflow/macro by name.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
]


class WarmAgentEngine:
    """Maintains warm NPU/PipeWire/HTTP connections and rolling conversation memory."""

    _utterance = ""  # what the voice service calls the sentence that this request comes from
    _said = ""
    _from_voice = _read_back = _typed = _may_run = False
    _assumed_front: dict[str, Any] | None = None

    def __init__(self) -> None:
        self.cfg = load_config()
        self.op = ThreeSpeedOperator(
            zmq_endpoint=self.cfg.npu.option_b_zmq,
            model_path=self.cfg.option_b_onnx if self.cfg.option_b_onnx.is_file() else None,
            dry_run=not self.cfg.control.live_execute,
            repro_root=self.cfg.paths.repro_dir,
        )
        self.flm = FlmVisionClient(base_url=self.cfg.npu.option_a_url)
        self.tts = LocalVoiceTTS(voice_name=self.cfg.voice.tts_voice)
        self.http = httpx.Client(timeout=120.0)
        self._run_lock = threading.Lock()
        self._cancel_event = threading.Event()  # belongs to the newest request
        self._cancel_lock = threading.Lock()
        self._active_cancel = self._cancel_event  # belongs to the request that is running
        self._deadline = float("inf")
        self._send_thinking_switch = not self.cfg.llm.thinking
        self._busy = False
        self.op.screen_map = make_screen_map(self.op)
        self._hands = Hands()
        self._discard_pending = threading.Event()
        self._control_stamp = read_control().get("ts")
        self._init_context()
        self._warm_npu()
        if self.cfg.control.dev_overlay:
            set_dev_overlay(True, clear_boxes=False)
        if self.cfg.voice.tts_on_voice or self.cfg.voice.tts_always:
            threading.Thread(target=self.tts.ensure_loaded, daemon=True).start()

    def _warm_npu(self) -> None:
        """Warm the ZMQ FlexMLRT worker once at daemon startup so Turn 1 hits native NPU speed."""
        try:
            if self.op.parser.detector is not None:
                if not self.op.parser.npu_detector_connected:
                    self.op.parser.npu_detector_connected = self.op.parser.detector.connect()
                if self.op.parser.npu_detector_connected:
                    from PIL import Image
                    dummy = Image.new("RGB", self.op.parser.detector.input_size, (0, 0, 0))
                    self.op.parser.detector.detect(dummy)
        except Exception:
            pass

    def _supersede(self) -> threading.Event:
        """Cancel every earlier request and return a cancel flag for a new one.

        Each request has its own flag, so starting one can never un-cancel another.
        """
        with self._cancel_lock:
            self._cancel_event.set()
            self._cancel_event = threading.Event()
            cancel = self._cancel_event
        self.tts.stop_speaking()
        return cancel

    def _clear_context(self) -> None:
        """Discard observations and conversation state together under _run_lock."""
        self.op.last_image = None
        self.op.last_elements = []
        self._init_context()

    def _init_context(self) -> None:
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": AGENT_SYSTEM_PROMPT}]
        self._utterance = ""
        self._levels = LevelGuard()
        self._closing = CloseGuard()
        self._screens = screen_guard.ScreenGuard()
        self._clicks = click_target.ClickGuard()
        self._look: list[dict[str, Any]] = []  # a look taken for the model before it answers a click request
        self._was_action = False  # the previous request asked for an action
        self._was_question = False  # and Waypilot answered it with a question
        self._own_question = False  # which came from Waypilot's code, so that "no" always means: do nothing
        self._before_question: list[dict[str, Any]] | None = None  # the history before that request
        self._last_execute: bool | None = None
        self._level_reports: list[str] = []
        self._early: list[dict[str, Any]] = []  # steps done while the user was still speaking: {utterance, step, final}
        self._last_step = ""  # the last command that was carried out, for "no, I meant Firefox"
        self._last_click: tuple[click_target.Target, tuple[int, int]] | None = None
        self._from_voice = False
        self._failed = False  # the step that just ran did not work
        self._assumed_front: dict[str, Any] | None = None  # in a dry run, the window that an earlier step would have opened
        self._rest = ""  # what is left of a sentence for the model, after the steps that needed no model
        self._done_before: list[str] = []
        self._said = ""  # the whole request, while self._clicks.said is only the step that runs
        self._read_back = False  # the user has seen in the countdown what will be typed and sent
        self._typed = False  # something was typed in this request
        self._to_run: tuple[str, dict[str, Any]] | None = None  # (text, window) for a terminal, waiting for a yes
        self._run_question = ""
        self._left = ""  # the part of the request that is not done yet
        self._to_send: tuple[str, str, dict[str, Any]] | None = None  # (what is left, the request, window), waiting for a yes
        self._confirmed_run: tuple[str, dict[str, Any]] | None = None  # what the previous request asked about
        self._may_run = False

    def _prepare_context(self, execute: bool) -> None:
        # A stop and resume may both happen between requests, even if the cancel RPC was lost.
        stamp = read_control().get("ts")
        if (self._discard_pending.is_set() or stamp != self._control_stamp
                or self._last_execute is not None and self._last_execute != execute):
            self._discard_pending.clear()
            self._clear_context()
        self._control_stamp = stamp
        self._last_execute = execute
        self.op.input.dry_run = not execute

    def reset_memory(self) -> None:
        self._supersede()
        with self._run_lock:
            self._clear_context()

    def cancel(self) -> None:
        with self._cancel_lock:
            self._discard_pending.set()  # never wait for the running tool to release _run_lock
            self._cancel_event.set()
        self.tts.stop_speaking()

    def listen(self, on: bool) -> None:
        """The user is speaking: read the screen now, so that it is known when they finish."""
        if on:
            self.op.screen_map.watch(60.0)
        else:
            self.op.screen_map.stop()

    def run_early(self, step: str, utterance: str, execute: bool) -> dict[str, Any]:
        """Open or switch to an app that the user has named, while they are still speaking.

        Only this is allowed on an unfinished sentence, because it destroys nothing and is easily undone.
        """
        execute = execute and live_execution_allowed()
        parsed = quick_commands.parse_app(step)
        known = parsed is not None and quick_commands.find_app(parsed[0], APP_ALIASES, _scan_desktop_entries)
        if parsed is None or not known or not utterance or (execute and is_emergency_stopped()):
            return {"ok": False, "error": "not a step to start early"}
        cancel = self._supersede()
        with self._run_lock:
            if cancel.is_set():
                return {"ok": False, "error": "replaced"}
            self._active_cancel, self._busy = cancel, True
            started = time.perf_counter()
            log_lines: list[str] = []
            completed = False
            try:
                self._prepare_context(execute)
                self._utterance = utterance
                self._new_request(step, from_voice=True)
                self._level_reports, self._failed = [], False
                history = list(self.messages)
                final = self._quick_command(step, log_lines)
                self.messages = history  # the finished sentence is what counts
                if final is None or self._failed:
                    return {"ok": False, "error": "left for later"}
                self._early.append({"utterance": utterance, "app": parsed[0], "final": final})
                completed = True
                return {"ok": True, "final": final}
            finally:
                self._busy = False
                self._write_logs(started, execute, True, 0, completed, early=True)
                trace.write("\n".join([f"[early] {step!r} execute={execute} ok={completed}", *log_lines]))

    def _new_request(self, goal: str, from_voice: bool) -> None:
        """Every guard judges the words of the step that is about to run."""
        self._levels.new_request(goal, from_voice)
        self._closing.new_request(goal)
        self._screens.new_request(goal)
        self._clicks.new_request(goal, action_check.is_bare_yes)

    def stop_tts(self) -> None:
        self.tts.stop_speaking()

    def _prune_history(self, max_non_system: int = 14) -> None:
        """Keep recent text context warm while stripping stale base64 images."""
        sys_msg = self.messages[0]
        rest = self.messages[1:]
        # Strip base64 images from all messages older than the last 2 turns
        for m in rest[:-2]:
            c = m.get("content")
            if isinstance(c, list):
                text_only = " ".join(p.get("text", "") for p in c if p.get("type") == "text")
                m["content"] = f"{text_only} [previous screen image pruned]"
        if len(rest) > max_non_system:
            rest = rest[-max_non_system:]
            # Never start mid-tool-response
            while rest and rest[0].get("role") == "tool":
                rest.pop(0)
        self.messages = [sys_msg, *rest]

    def _set_level(self, args: dict[str, Any]) -> dict[str, Any]:
        setting = str(args.get("setting", ""))
        percent = None if args.get("percent") is None else int(args["percent"])
        change = None if args.get("change") is None else int(args["change"])
        if (why := self._levels.refusal(setting, percent, change, lambda: get_volume()[0])) is not None:
            return {"ok": False, "error": why}
        if self.op.input.dry_run:
            self._levels.record(setting, None)
            return {"ok": True, "dry_run": True, "would_set": args}
        res = set_level(setting, percent=percent, change=change, monitor=str(args.get("monitor") or ""))
        if res.get("ok"):
            was = res.get("was_percent")
            if isinstance(was, dict):
                was = next(iter(was.values())) if len(was) == 1 else None
            self._levels.record(setting, was)
            if "report" in res:
                self._level_reports.append(res["report"])
        return res

    def _wait_for_hands(self, name: str, args: dict[str, Any]) -> str | None:
        """Wait while the user has the mouse. Returns why the action must not go ahead after that, or None."""
        spot = self._spot_of(name, args)
        before = self._picture_at(*spot) if spot else None
        start = time.monotonic()

        def _say() -> None:
            publish_toast("You have the mouse. I'll go on when you let go.", duration_s=60.0)

        if not self._hands.wait(lambda: self._stopped(True), _say):
            return None
        self._deadline += time.monotonic() - start
        if self._stopped(True):
            raise Cancelled
        publish_toast(action_check.step_text(name, args), duration_s=30.0)
        if name in ("hold_key", "run_reflex_procedure"):
            return "You took the mouse, so I stopped before pressing any keys. Please ask again if you still want it."
        if spot and before is not None:
            frame = self.op.capturer._try_pipewire_shm()
            now = self._picture_at(*spot, frame[0]) if frame else None
            if now is None or now.shape != before.shape or np.abs(now - before).mean() > 12:
                return "The screen changed while you had the mouse, so nothing was clicked. Please ask again."
        return None

    def _wait_for_text(self, text: str, gone: bool, limit_s: float) -> dict[str, Any]:
        """Watch the screen until these words are there, or gone. A new request or a stop ends the wait."""
        if not click_target.key(text):
            return {"ok": False, "error": "There are no words to wait for."}
        window = get_active_window().get("id")
        last: tuple[float | None, bool] | None = None

        def seen() -> bool | None:
            nonlocal last
            stamp = self.op.screen_map.stamp()
            if last is not None and stamp is not None and stamp == last[0]:
                return last[1]
            texts = self.op.screen_map.texts()
            if texts is None:
                last = None
                return None
            last = stamp, (waiting.lingers if gone else waiting.shows)(text, click_target.screen_items(texts, self._said))
            return last[1]

        def sure() -> bool:
            """The window that was in front is still in front, or was closed. Otherwise something may cover the words."""
            if not gone or window is None or get_active_window().get("id") == window:
                return True
            return all(w.get("id") != window for w in list_windows())

        started = time.monotonic()
        how = waiting.watch(seen, gone, limit_s, lambda: self._stopped(not self.op.input.dry_run), sure)
        waited = time.monotonic() - started
        self._deadline += waited
        if how == "stopped":
            raise Cancelled
        if how == "yes":
            return {"ok": True, "waited_s": round(waited, 1)}
        why = {
            "never": f'I never saw "{text}" on this screen, so I can\'t tell whether it is gone.',
            "blind": "I can't see the screen at the moment.",
            "late": f'I stopped waiting: after {_spoken_time(limit_s)}, "{text}" {"is still on the screen" if gone else "has not appeared"}.',
        }[how]
        return {"ok": False, "error": why}

    def _wait_step(self, wait: waiting.Wait, log_lines: list[str]) -> str:
        """Carry out "wait until Save appears" and word the answer."""
        tc = self._tool_call("wait_for_text", {"text": wait.name, "gone": wait.gone, "timeout_s": waiting.LIMIT_S, "asked": True})
        result, _img = self._run_tool_call(tc, log_lines)
        log_lines.append(f"  <- {result[:220]}")
        data = json.loads(result)
        self._failed = not data.get("ok")
        return str(data.get("error") or f'"{wait.name}" {"is gone" if wait.gone else "is there"}.')

    def _front(self) -> dict[str, Any]:
        """The window that keys go to. In a dry run, the one that an earlier step would have opened."""
        return self._assumed_front or get_active_window()

    def _count_down(self) -> None:
        """Show what was heard, and go on unless the user cancels."""
        self._read_back = True
        window = self._front()
        started = checked = time.monotonic()
        token = start_countdown(f"I heard: {self._said}", sending.read_seconds(self._said), self.op.input.dry_run)
        unclear = moved = False
        why_ask = ""
        try:
            while not self._stopped(True):
                count = read_overlay().get("countdown") or {}
                if count.get("id") != token or count.get("cancelled_by"):
                    break
                if count.get("deaf") or not count.get("hearing") and time.monotonic() - started > sending.MIC_S:
                    why_ask = sending.DEAF
                    break
                if count.get("talked_over"):
                    why_ask = sending.TALKED_OVER
                    break
                late = time.time() - float(count["ends_at"]) if count.get("hearing") else -1.0
                if late >= sending.GRACE_S:
                    if not count.get("speaking") or float(count.get("judged_at", 0.0)) >= float(count["ends_at"]):
                        break
                    if late >= sending.GRACE_S + sending.SPEAKING_LIMIT_S:
                        unclear = True
                        break
                if time.monotonic() - checked >= FRONT_CHECK_S:
                    now, checked = self._front(), time.monotonic()
                    if now.get("id") and now.get("id") != window.get("id"):  # even if it goes away again: the keys may land elsewhere
                        moved = True
                        break
                time.sleep(0.03)
        finally:
            cancelled_by = end_countdown(token)
        self._deadline += time.monotonic() - started
        if self._stopped(True):
            raise Cancelled
        if unclear or cancelled_by:
            self._last_step = self._said  # for "no, I meant hi there"
            raise NotSent("" if cancelled_by == "talk" else "I could not tell whether you said cancel, so I typed nothing." if unclear else "Cancelled. Nothing was typed.")
        if moved or self._front().get("id") != window.get("id"):
            raise NotSent("Another window came to the front, so I typed nothing. Please say it again.")
        if why_ask:
            self._to_send = (self._left or self._said, self._said, window)
            raise NotSent(f"{why_ask} Shall I send it?")

    def _enter_in_terminal(self, name: str, args: dict[str, Any]) -> str | None:
        """Why this must not be done yet: in a terminal, Enter runs what was typed before the user has seen it."""
        text = str(args.get("text") or "")
        if name in ("paste_text", "type_text"):
            enters = "\n" in text or _to_bool(args.get("press_enter"))
        elif name == "hold_key":
            enters, text = self._typed and sending.is_enter(args.get("key")), ""
        else:
            steps_ = [s for s in args.get("steps") or [] if isinstance(s, dict)]
            typed = " ".join(str(s.get("text") or "") for s in steps_ if s.get("op") == "type")
            enters = "\n" in typed or (bool(typed) or self._typed) and any(sending.is_enter(s.get("key")) for s in steps_)
            text = typed
        if not enters or not quick_commands.TERMINAL.search(str((window := self._front()).get("cls") or "")):
            return None
        self._ask_to_run(text.strip(), window)
        return f"{self._run_question} Ask the user exactly that, then stop."

    def _ask_to_run(self, text: str, window: dict[str, Any]) -> str:
        self._to_run = (text, window)
        shown = f'"{text[:200]}"' if text else "what was typed"
        self._run_question = f"In a terminal, Enter runs {shown} as a command. Shall I run it?"
        return self._run_question

    def _run_confirmed(self, goal: str, log_lines: list[str]) -> str | None:
        """Type and run what the user has just said yes to, in the same window."""
        if self._confirmed_run is None or not _RUN_IT.match(goal):
            return None
        (text, window), self._confirmed_run = self._confirmed_run, None
        if not self.op.input.dry_run and get_active_window().get("id") != window.get("id"):
            return "Another window is in front now, so I ran nothing. Please ask again."
        calls = [("paste_text", {"text": text, "window": str(window.get("cls") or "")})] if text else []
        calls.append(("hold_key", {"key": "enter"}))
        self._may_run = True
        try:
            for tool, args in calls:
                result, _img = self._run_tool_call(self._tool_call(tool, args), log_lines)
                log_lines.append(f"  <- {result[:220]}")
                failures = action_check.Failures()
                failures.add_result(tool, result)
                if (why := failures.correct("")):
                    return why
        finally:
            self._may_run = False
        if self.op.input.dry_run:
            return action_check.dry_run_answer([action_check.would_do(tool, args) for tool, args in calls])
        return f'I ran "{text[:200]}".' if text else "I pressed Enter."

    def _spot_of(self, name: str, args: dict[str, Any]) -> tuple[int, int] | None:
        if name == "click_element":
            return next(((e.cx, e.cy) for e in self.op.last_elements if e.id == int(args["element_id"])), None)
        if name == "drag":
            return int(args["x1"]), int(args["y1"])
        return (int(args["x"]), int(args["y"])) if name == "click_xy" else None

    def _dispatch(self, name: str, args: dict[str, Any]) -> tuple[str, str | None]:
        if name in ("click_element", "click_xy", "drag", "browser_click", "browser_fill", "run_reflex_procedure"):
            if (why := self._clicks.refusal(name, args, self.op.last_elements, getattr(self.op.last_image, "size", (1, 1)))) is not None:
                return json.dumps({"ok": False, "error": why}), None
            if name.startswith("browser_") and not args.get("tab_query"):
                args["tab_query"] = self._clicks.page_tab  # the numbers belong to the page that was looked at
        if name in ("hold_key", "run_reflex_procedure"):
            keys = [args.get("key")] if name == "hold_key" else [s.get("key") for s in args.get("steps") or [] if isinstance(s, dict)]
            if any(k and sending.typed_letter(k, self._said) for k in keys):
                # Letter by letter, nothing would check which window receives the text.
                return json.dumps({"ok": False, "error": "Nothing was pressed. Type text with paste_text, not with single keys."}), None
        if name in ("paste_text", "type_text", "hold_key", "run_reflex_procedure"):
            if not self._may_run and (why := self._enter_in_terminal(name, args)) is not None:
                return json.dumps({"ok": False, "error": why}), None
        if self._from_voice and not self._read_back and name in _WRITES and sending.sends(self._said):
            self._count_down()
        if name in HANDS_ON and not self.op.input.dry_run and (why := self._wait_for_hands(name, args)) is not None:
            return json.dumps({"ok": False, "error": why}), None
        if name == "scroll" and self.op.input.frame is None:
            self.op.input.frame = read_stream_frame()
        if name not in action_check.LOOKING:
            timeline.note(self._utterance, "act", tool=name)
        result, image = self._dispatch_checked(name, args)
        failed = '"error"' in result[:200] and name != "browser_get_elements"
        if name in ("paste_text", "type_text") and not failed:
            self._typed = True
        if name in ("see_screen", "zoom_region", "get_screen_state") and not failed:
            self._clicks.saw_screen()
        elif name == "wait_for_text":
            self._clicks.changed()  # what was seen before the wait is out of date
        elif name == "browser_get_elements":
            self._clicks.saw_page(json.loads(result).get("elements") or [], args.get("tab_query"))
        elif name not in action_check.LOOKING | NOT_ON_SCREEN and not (name == "browser_fill" and not _to_bool(args.get("press_enter"))):
            self._clicks.changed()
        return result, image

    def _dispatch_checked(self, name: str, args: dict[str, Any]) -> tuple[str, str | None]:
        # Reconnect NPU sidecar automatically if it was started after daemon boot
        if name in ("see_screen", "zoom_region", "get_screen_state"):
            self.op.ensure_npu_connected()

        if name in ("paste_text", "type_text") and not self.op.input.dry_run:
            if (why := wrong_window(str(args.get("window", "")))) is not None:
                return json.dumps({"error": why}), None

        if name == "switch_monitor":
            target = str(args.get("monitor", "other"))
            if len(get_outputs()) > 1 and not (target := self._screens.target(target)):
                return json.dumps({"ok": False, "not_asked": True, "error": screen_guard.REFUSED}), None
            res = switch_monitor(target)
            if res.get("ok"):
                self._screens.record_switch()
            return json.dumps(res), None

        if name == "set_level":
            return json.dumps(self._set_level(args)), None

        if name == "system_info":
            return json.dumps(system_info()), None

        if name == "list_windows":
            return json.dumps(list_windows()), None

        if name == "launch_app":
            if self.op.input.dry_run:
                return json.dumps({"ok": True, "dry_run": True, "would_launch": args["query"]}), None
            return json.dumps(launch_app(str(args["query"]))), None

        if name == "focus_window":
            if self.op.input.dry_run:
                return json.dumps({"ok": True, "dry_run": True, "would_focus": args["query"]}), None
            return json.dumps(focus_window(str(args["query"]))), None

        if name == "open_url":
            if self.op.input.dry_run:
                return json.dumps({"ok": True, "dry_run": True, "would_open": args["url"]}), None
            return json.dumps(open_url(str(args["url"]))), None

        if name == "see_screen":
            region = str(args.get("region", "full"))
            include_ocr = _to_bool(args.get("include_ocr"), True)
            summary, b64 = _render_som_image(self.op, region, include_ocr=include_ocr)
            return summary, b64

        if name == "wait_for_text":
            limit = min(waiting.LIMIT_S, max(1.0, float(args.get("timeout_s") or 120.0)))
            if self.op.input.dry_run and not args.get("asked"):
                limit = min(limit, DRY_WAIT_S)  # the model's earlier steps did not happen, so it may wait in vain
            return json.dumps(self._wait_for_text(str(args["text"]), _to_bool(args.get("gone")), limit)), None

        if name == "zoom_region":
            summary, b64 = _render_zoom_image(
                self.op,
                int(args["x"]),
                int(args["y"]),
                int(args.get("size", 640)),
            )
            return summary, b64

        if name == "get_screen_state":
            obs = self.op.observe(
                active_window=_to_bool(args.get("active_window"), False),
                diff_only=_to_bool(args.get("diff_only"), False),
                include_ocr=_to_bool(args.get("include_ocr"), False),
            )
            return f"screen={obs['screen_size']} npu={obs['npu_connected']} timings={obs['timings']}\n{obs['text']}", None

        if name == "click_element":
            before = self.op.capturer._try_pipewire_shm()
            before_img = before[0] if before else self.op.last_image
            res = self.op.click_element(
                int(args["element_id"]),
                button=str(args.get("button", "left")),
                double=_to_bool(args.get("double"), False),
                words=next((self._clicks.words_for(e) for e in self.op.last_elements if e.id == int(args["element_id"])), ""),
            )
            res.update(self.op.verify_visual_change(before_img, (int(res["x"]), int(res["y"]))))
            return json.dumps(res), None

        if name == "click_xy":
            before = self.op.capturer._try_pipewire_shm()
            before_img = before[0] if before else self.op.last_image
            rec = self.op.input.click_abs(
                int(args["x"]),
                int(args["y"]),
                button=str(args.get("button", "left")),
                double=_to_bool(args.get("double"), False),
                label=str(args.get("label", "")) or f"({args['x']},{args['y']})",
            )
            res = {"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}
            res.update(self.op.verify_visual_change(before_img, (int(args["x"]), int(args["y"]))))
            return json.dumps(res), None

        if name == "scroll":
            before = self.op.capturer._try_pipewire_shm()
            before_img = before[0] if before else self.op.last_image
            rec = self.op.input.scroll(
                int(args["clicks"]),
                x=int(args["x"]) if args.get("x") is not None else None,
                y=int(args["y"]) if args.get("y") is not None else None,
            )
            res = {"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}
            res.update(self.op.verify_visual_change(before_img))
            return json.dumps(res), None

        if name == "drag":
            return json.dumps(self.op.drag(
                int(args["x1"]), int(args["y1"]), int(args["x2"]), int(args["y2"]),
                duration_ms=int(args.get("duration_ms", 260)),
            )), None

        if name == "paste_text":
            rec = self.op.input.paste_text(str(args["text"]))
            if _to_bool(args.get("press_enter"), False):
                time.sleep(0.04)
                self.op.input.hold_key("enter", hold_ms=40)
            return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}), None

        if name == "type_text":
            rec = self.op.input.type_text(str(args["text"]))
            return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}), None

        if name in ("hold_key", "run_reflex_procedure"):
            # Reflex steps are checked before any of them runs.
            combos = [args.get("key")] if name == "hold_key" else [st.get("key") for st in args.get("steps") or [] if isinstance(st, dict)]
            if (why := self._closing.refusal([str(c) for c in combos if c], get_active_window)) is not None:
                return json.dumps({"ok": False, "error": why}), None

        if name == "hold_key":
            before = self.op.capturer._try_pipewire_shm()
            before_img = before[0] if before else self.op.last_image
            rec = self.op.input.hold_key(str(args["key"]), hold_ms=int(args.get("hold_ms", 60)))
            res = {"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}
            res.update(self.op.verify_visual_change(before_img))
            return json.dumps(res), None

        if name == "analyze_screen_flm":
            if not self.flm.is_online():
                return json.dumps({"error": "Option A FastFlowLM is not running; use see_screen() instead."}), None
            el_id = args.get("element_id")
            if el_id is not None and self.op.last_image is not None:
                el = self.op.find_element(int(el_id))
                w, h = self.op.last_image.size
                x1, y1, x2, y2 = el.bbox
                img = self.op.last_image.crop((max(0, x1 - 24), max(0, y1 - 24), min(w, x2 + 24), min(h, y2 + 24)))
            else:
                img, _ = self.op.capturer.capture()
            return json.dumps(self.flm.analyze_image(img, str(args["prompt"]))), None

        if name == "run_reflex_procedure":
            problem = check_reflex_steps(list(args["steps"]))
            if problem is None and any(st["op"] == "type" and not st.get("window") for st in args["steps"]):
                problem = "Every 'type' step needs a window field naming the app that should receive the text. Nothing was run."
            if problem is not None:
                return json.dumps({"error": problem}), None
            return json.dumps(self.op.run_reflex_procedure(list(args["steps"]), max_iterations=int(args.get("max_iterations", 1)))), None

        if name == "save_repro_bundle":
            p = self.op.ring.dump_repro_bundle(self.op.repro_root, reason=str(args.get("reason", "bug_capture")))
            return json.dumps({"bundle_path": str(p)}), None

        # Chrome CDP Browser Bridge
        cdp_url = self.cfg.browser.cdp_url
        if name == "browser_list_tabs":
            return json.dumps(browser_list_tabs(cdp_url=cdp_url)), None

        if name == "browser_switch_tab":
            if self.op.input.dry_run:
                return json.dumps({"ok": True, "dry_run": True, "would_switch_tab": args["query"]}), None
            return json.dumps(browser_switch_tab(args["query"], cdp_url=cdp_url)), None

        if name == "browser_navigate":
            if self.op.input.dry_run:
                return json.dumps({"ok": True, "dry_run": True, "would_navigate": args["url"]}), None
            return json.dumps(
                browser_navigate(
                    str(args["url"]),
                    tab_query=args.get("tab_query"),
                    new_tab=_to_bool(args.get("new_tab"), False),
                    cdp_url=cdp_url,
                )
            ), None

        if name == "browser_get_elements":
            return json.dumps(
                browser_get_elements(
                    filter_text=str(args.get("filter_text", "")),
                    limit=int(args.get("limit", 60)),
                    tab_query=args.get("tab_query"),
                    cdp_url=cdp_url,
                )
            ), None

        if name == "browser_click":
            if self.op.input.dry_run:
                return json.dumps({"ok": True, "dry_run": True, "would_browser_click": int(args["wp_id"]), "clicked": self._clicks.page.get(int(args["wp_id"]), "")}), None
            return json.dumps(browser_click(int(args["wp_id"]), tab_query=args.get("tab_query"), cdp_url=cdp_url)), None

        if name == "browser_fill":
            if self.op.input.dry_run:
                return json.dumps({"ok": True, "dry_run": True, "would_browser_fill": int(args["wp_id"]), "text": str(args["text"])}), None
            return json.dumps(
                browser_fill(
                    int(args["wp_id"]),
                    str(args["text"]),
                    press_enter=_to_bool(args.get("press_enter"), False),
                    tab_query=args.get("tab_query"),
                    cdp_url=cdp_url,
                )
            ), None

        if name == "browser_read_page":
            return json.dumps(
                browser_read_page(
                    max_chars=int(args.get("max_chars", 4000)),
                    tab_query=args.get("tab_query"),
                    cdp_url=cdp_url,
                )
            ), None

        # Clipboard, Recent Files, Persistent Memory
        if name == "read_clipboard":
            return json.dumps(read_clipboard(max_chars=int(args.get("max_chars", 4000)))), None

        if name == "find_recent_files":
            return json.dumps(
                find_recent_files(
                    folder=str(args.get("folder", "Downloads")),
                    pattern=str(args.get("pattern", "*")),
                    limit=int(args.get("limit", 10)),
                )
            ), None

        if name == "remember_fact":
            return json.dumps(remember_fact(str(args["key"]), str(args["value"]))), None

        if name == "forget_fact":
            return json.dumps(forget_fact(str(args["key"]))), None

        # Saved Reflex Workflows
        if name in ("save_workflow", "delete_workflow"):
            if not action_check.names_a_workflow(self._clicks.said):
                return json.dumps({"ok": False, "error": "Not done: the user did not ask to save or delete a workflow."}), None
            if self.op.input.dry_run:
                return json.dumps({"ok": True, "dry_run": True, f"would_{name}": str(args["name"])}), None

        if name == "save_workflow":
            return json.dumps(
                save_workflow(
                    str(args["name"]),
                    str(args.get("description", "")),
                    list(args["steps"]),
                )
            ), None

        if name == "list_workflows":
            return json.dumps({"ok": True, "workflows": list_workflows()}), None

        if name == "run_workflow":
            return json.dumps(
                run_workflow(
                    str(args["name"]),
                    self.op,
                    dry_run=self.op.input.dry_run,
                    cdp_url=cdp_url,
                    cancel_event=self._active_cancel,
                )
            ), None

        if name == "delete_workflow":
            return json.dumps(delete_workflow(str(args["name"]))), None

        return json.dumps({"error": f"Unknown tool: {name}"}), None

    def dev_scan(self, region: str = "full", duration_s: float = 15.0, include_ocr: bool = True) -> dict[str, Any]:
        """Run an instant NPU 640 + RapidOCR scan and render clickable boxes onto the live desktop overlay."""
        with self._run_lock:
            self.op.ensure_npu_connected()
            t0 = time.perf_counter()
            summary, _b64 = _render_som_image(
                self.op,
                region,
                include_ocr=include_ocr,
                publish_dev_force=True,
                dev_duration_s=duration_s,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            npu_count = sum(1 for el in self.op.last_elements if el.kind == "object")
            ocr_count = sum(1 for el in self.op.last_elements if el.kind == "text")
            return {
                "ok": True,
                "region": region,
                "total_boxes": len(self.op.last_elements),
                "npu_boxes": npu_count,
                "ocr_boxes": ocr_count,
                "elapsed_ms": elapsed_ms,
                "summary_head": summary.splitlines()[0] if summary else "",
            }

    def run_saved_workflow(self, name: str, execute: bool) -> dict[str, Any]:
        execute = execute and live_execution_allowed()
        cancel = self._supersede()
        with self._run_lock:
            self._active_cancel = cancel
            self._busy = True
            try:
                if execute and is_emergency_stopped():
                    msg = "Blocked: Emergency Stop is active (press ⌃⌥U to resume)."
                    publish_toast(msg, level="danger", duration_s=4.0)
                    return {"ok": False, "error": msg}
                return run_workflow(
                    name,
                    self.op,
                    dry_run=not execute,
                    cdp_url=self.cfg.browser.cdp_url,
                    cancel_event=cancel,
                )
            finally:
                self._busy = False

    def _stopped(self, execute: bool) -> bool:
        return self._active_cancel.is_set() or (execute and is_emergency_stopped())

    def _post_llm(self, temperature: float, execute: bool) -> httpx.Response:
        """Ask the model, giving up as soon as the user stops or replaces the request."""
        box: dict[str, Any] = {}
        socks: list[socket.socket] = []

        def _trace(event: str, info: dict[str, Any]) -> None:
            if event == "connection.connect_tcp.complete":
                socks.append(info["return_value"].get_extra_info("socket"))

        body = {
            "model": self.cfg.llm.model,
            "messages": self.messages,
            "tools": DAEMON_TOOLS_SCHEMA,
            "temperature": temperature,
            "max_tokens": self.cfg.llm.max_tokens,
        }
        if self._send_thinking_switch:
            body["chat_template_kwargs"] = {"enable_thinking": False}

        def _worker() -> None:
            try:
                box["resp"] = self.http.post(
                    self.cfg.llm.api_url,
                    json=body,
                    # One connection per request, so that dropping it stops only this reply.
                    headers={"Connection": "close"},
                    extensions={"trace": _trace},
                )
            except Exception as ex:
                box["error"] = ex

        worker = threading.Thread(target=_worker, daemon=True)
        worker.start()
        slow_at: float | None = time.monotonic() + LLM_SLOW_SECONDS
        while worker.is_alive():
            worker.join(0.05)
            if slow_at is not None and worker.is_alive() and time.monotonic() > slow_at:
                slow_at = None
                publish_toast("The AI model is taking longer than usual.", level="info", duration_s=30.0, dry_run=not execute)
            late = time.monotonic() > self._deadline
            if worker.is_alive() and (late or self._stopped(execute)):
                for sock in socks:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                worker.join(1.0)
                raise OutOfTime if late else Cancelled
        if "error" in box:
            raise box["error"]
        return box["resp"]

    def _post_llm_patiently(self, temperature: float, execute: bool, log_lines: list[str]) -> httpx.Response:
        """Like _post_llm, but if the server crashed, wait for it to come back and ask the same again."""
        give_up, wait = time.monotonic() + LLM_RESTART_SECONDS, 1.0
        while True:
            resp, problem = None, ""
            try:
                resp = self._post_llm(temperature, execute)
                if resp.status_code in (502, 503) or (resp.status_code == 500 and SERVER_CRASHED.search(resp.text)):
                    problem = f"{resp.status_code} {resp.text[:200]}"
            except httpx.TimeoutException:
                raise
            except httpx.TransportError as ex:
                problem = f"{type(ex).__name__} {ex}"
                if time.monotonic() + wait > give_up:
                    raise
            if resp is not None and (not problem or time.monotonic() + wait > give_up):
                return resp
            log_lines.append(f"  model server is not answering, trying again in {wait:.0f} s: {problem}")
            publish_toast("The AI model is restarting. One moment.", level="info", duration_s=wait + 30.0, dry_run=not execute)
            until = min(time.monotonic() + wait, self._deadline)
            while time.monotonic() < until:
                if self._stopped(execute):
                    raise Cancelled
                time.sleep(0.05)
            if time.monotonic() >= self._deadline:
                raise OutOfTime
            wait = min(wait * 2, 4.0)

    def _ask_llm(self, execute: bool, log_lines: list[str]) -> dict[str, Any]:
        """Return the model's next message, retrying replies that the server could not parse."""
        for attempt in range(1, LLM_ATTEMPTS + 1):
            # The same request at the same low temperature tends to fail the same way again.
            resp = self._post_llm_patiently(self.cfg.llm.temperature + 0.25 * (attempt - 1), execute, log_lines)
            if attempt < LLM_ATTEMPTS and resp.status_code in RETRY_STATUS:
                log_lines.append(f"  model server returned {resp.status_code}, retrying: {resp.text[:200]}")
                continue
            if resp.status_code in (400, 422) and self._send_thinking_switch:
                # Perhaps this server does not know the setting that turns long reasoning off.
                self._send_thinking_switch = False
                log_lines.append(f"  model server refused the request ({resp.status_code}), retrying without the thinking setting")
                resp = self._post_llm(self.cfg.llm.temperature, execute)
            resp.raise_for_status()
            choice = resp.json()["choices"][0]
            msg = choice["message"]
            if choice.get("finish_reason") == "length":
                log_lines.append(f"  reply cut off at {self.cfg.llm.max_tokens} tokens")
                if not msg.get("tool_calls") and not (msg.get("content") or "").strip():
                    raise RuntimeError("the model thought for too long without answering. Try asking for one thing at a time.")
            return msg
        raise AssertionError("unreachable")

    def _run_tool_call(self, tc: dict[str, Any], log_lines: list[str]) -> tuple[str, str | None]:
        fn = tc["function"]["name"]
        raw_args = tc["function"].get("arguments") or "{}"
        try:
            args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            if not isinstance(args, dict):
                raise ValueError("arguments must be a JSON object")
        except ValueError as ex:
            log_lines.append(f"  -> {fn}: unreadable arguments {str(raw_args)[:120]!r}")
            return json.dumps({"error": f"Arguments were not valid JSON ({ex}). Call the tool again."}), None
        log_lines.append(f"  -> {fn}({args})")
        publish_toast(action_check.step_text(fn, args), duration_s=30.0, dry_run=self.op.input.dry_run)
        try:
            return self._dispatch(fn, args)
        except Cancelled:
            raise
        except KeyError as ex:
            return json.dumps({"error": f"Missing or unknown value: {ex}"}), None
        except Exception as ex:
            return json.dumps({"error": str(ex) or type(ex).__name__}), None

    def _quick_command(self, goal: str, log_lines: list[str]) -> str | None:
        """Carry out an exact, unambiguous command without the model. The same tools, so the same checks apply."""
        if (wait := waiting.parse(goal)) is not None:
            return self._wait_step(wait, log_lines)
        volume = self._levels.confirmed_volume()
        if volume is not None and action_check.is_bare_yes(goal):
            tool, args = "set_level", {"setting": "volume", "percent": volume}
        elif (level := quick_commands.parse_level(goal)) is not None:
            tool, args = "set_level", level
        elif (screen := quick_commands.parse_screen(goal)) and len(get_outputs()) > 1:
            tool, args = "switch_monitor", {"monitor": screen}
        elif (visit := self._visit(goal)) is not None:
            if visit[1] and re.search(rf"\b{re.escape(visit[1])}\b", format_memory_context(), re.I):
                return None
            tool, args = "open_url", {"url": visit[0]}
        elif (call := None if self._app(goal) else self._act_call(goal)) is not None:
            tool, args = call
        elif (parsed := quick_commands.parse_app(goal)) is not None:
            if re.search(rf"\b{re.escape(parsed[0])}\b", format_memory_context(), re.I):
                return None  # the user has told Waypilot something about this name
            call = quick_commands.app_call(goal, APP_ALIASES, _scan_desktop_entries, list_windows)
            if call is None:
                return None
            tool, args = call
        else:
            return None

        tc = self._tool_call(tool, args)
        result, _img = self._run_tool_call(tc, log_lines)
        log_lines.append(f"  <- {result[:220]}")
        failures = action_check.Failures()
        failures.add_result(tool, result, self._levels.question if tool == "set_level" else "")
        self._failed = '"error"' in result or '"ok": false' in result
        if '"dry_run": true' in result:
            final = action_check.dry_run_answer([action_check.would_do(tool, args)])
        elif self._level_reports:
            final = " ".join(self._level_reports)
        else:
            done = {"switch_monitor": f"Now watching {json.loads(result).get('watching') or 'the other screen'}.", "launch_app": "Opening {}.", "focus_window": "Switched to {}."}.get(tool, "").format(str(args.get("query", "")).title())
            done = done or quick_commands.done_text(tool, args)
            if '"verified": false' in result:
                done = done.replace("Switched to", "I asked KDE to switch to")
            final = failures.correct(done)
            if final != done and tool not in ("set_level", "switch_monitor") and self._hands_free(result):
                log_lines.append("  left to the model")
                return None
        # The model sees this like a call of its own, so that "a bit more" works afterwards.
        self.messages += [
            {"role": "user", "content": goal},
            {"role": "assistant", "content": "", "tool_calls": [tc]},
            {"role": "tool", "tool_call_id": tc["id"], "content": result},
            {"role": "assistant", "content": final},
        ]
        return final

    @staticmethod
    def _app(text: str) -> tuple[str, bool] | None:
        """Like parse_app(), but only for an app that is known. "Open a new tab" names none."""
        parsed = quick_commands.parse_app(text)
        return parsed if parsed and quick_commands.find_app(parsed[0], APP_ALIASES, _scan_desktop_entries) else None

    @classmethod
    def _visit(cls, goal: str, searching: bool = False) -> tuple[str, str] | None:
        """The website that the user names, unless an installed app has that name.

        A site that Chrome installed as an app is still a site if the user goes to it, or searches it next.
        """
        visit = quick_commands.parse_visit(goal)
        if visit is None or (app := cls._app(goal)) is None:
            return visit
        ids = quick_commands.find_app(app[0], APP_ALIASES, _scan_desktop_entries)
        return visit if (searching or not app[1]) and all(_WEB_APP.match(i) for i in ids) else None

    @staticmethod
    def _hands_free(result: str) -> bool:
        """False if the step was left undone because the user took the mouse. The model must not do it after all."""
        return "had the mouse" not in result and "took the mouse" not in result

    def _act_call(self, goal: str) -> tuple[str, dict[str, Any]] | None:
        """Scrolling, searching, keys and typing. Windows are only looked up if the words can mean one of these."""
        if (call := quick_commands.act_call(goal, None)) is None:
            if quick_commands.act_call(goal, {"cls": "browser", "caption": ""}) is None:
                return None
            front = self._assumed_front or self._front_window([w for w in list_windows() if not w.get("minimized")])
            if front is None or not front.get("active", True):
                return None  # keys would go to a window on the other screen
            call = quick_commands.act_call(goal, front)
        if call is not None and call[0] == "scroll" and (frame := read_stream_frame()) is not None:
            self.op.input.frame = frame
            call[1].update(x=frame.width // 2, y=frame.height // 2)
        return call

    def _is_step(self, text: str) -> bool:
        """True if this part of a sentence is a complete command that needs no model."""
        if waiting.parse(text) is not None:
            return True
        if quick_commands.parse_level(text) or quick_commands.parse_screen(text) or quick_commands.parse_visit(text):
            return True
        if self._app(text) is not None:
            return True
        if quick_commands.act_call(text, {"cls": "browser", "caption": ""}) is not None:
            return True
        target = click_target.parse(text)
        return target is not None and target.literal and not target.exact and not target.opening

    def _take_steps(self, goal: str, from_voice: bool, log_lines: list[str]) -> str | None:
        """Carry out "open Chrome and go to youtube.com" step by step.

        Returns None if this is a single command, or if the model must do the rest, which is then in self._rest.
        """
        first, rest = steps.leading(waiting.in_order(goal), self._is_step)
        early = [e for e in self._early if e["utterance"] == self._utterance] if self._utterance else []
        self._early = []
        todo = [*first, rest] if rest else first
        if len(todo) < 2 and not early:
            return None
        finals: list[str] = []
        known_site = before = ""
        pretended = False  # in a dry run, a wait for something that an earlier step would have caused
        front_before: Any = None  # the window in front when a wait began
        for i, step in enumerate(todo):
            if self._stopped(not self.op.input.dry_run):
                raise Cancelled
            parsed = quick_commands.parse_app(step)
            if early and parsed and parsed[0] == early[0]["app"]:
                finals.append(early.pop(0)["final"])
                log_lines.append(f"  {step!r} was done while the user was speaking")
                self._assume_front(step)
                before = step
                continue
            if early:  # the finished sentence says something else
                finals += [f"{e['final']} That was a mishearing." for e in early]
                early = []
            self._left = " and then ".join(todo[i:])
            following = todo[i + 1] if i + 1 < len(todo) else ""
            searching = quick_commands.searches_here(following)
            visit = self._visit(step, searching)
            if visit and visit[1] and searching and quick_commands.SITES[visit[1]][1]:
                known_site = visit[1]  # the results page is one step instead of two
                continue
            if known_site:
                step, known_site = quick_commands.search_on(step, known_site), ""
            self._new_request(step, from_voice)
            self._level_reports, self._failed = [], False
            wait = waiting.parse(step)
            if wait and before and self.op.input.dry_run:
                finals.append(action_check.dry_run_answer([action_check.would_do("wait_for_text", {"text": wait.name, "gone": wait.gone})]))
                pretended, before = True, step
                continue
            # Words such as "Uploading" may be gone before the screen settles.
            at_once = wait is not None and wait.gone and click_target.parse(before) is not None
            if before and not at_once and not self._ready_for(before):
                finals.append(f"\"{before.strip(' .').capitalize()}\" took too long, so I did not do the rest.")
                self._failed = True
                break
            if front_before is not None and get_active_window().get("id") != front_before and quick_commands.act_call(step, {"cls": "browser", "caption": ""}):
                finals.append(f'Another window came to the front while I waited, so I have not done the rest: "{" and ".join(todo[i:]).strip(" .")}".')
                self._failed = True
                break
            front_before = get_active_window().get("id") if wait else None  # the steps after this one may change the window
            if quick_commands.presses_enter(following) and (words := quick_commands.typed_text(step)):
                window = self._front()
                if quick_commands.TERMINAL.search(str(window.get("cls") or "")):
                    if todo[i + 2:]:
                        finals.append(f'I have not done the rest yet: "{" and ".join(todo[i + 2:]).strip(" .")}".')
                    finals.append(self._ask_to_run(words, window))
                    break
            final = self._quick_command(step, log_lines)
            if final is None and (pretended or self._assumed_front is not None) and (target := click_target.parse(step)) is not None and not target.opening:
                final = action_check.dry_run_answer([f"look for what to click: {step.strip(' .')}"])  # it is not on the screen now
            if final is None:
                final = self._click(step, log_lines)
            if final is None:
                self._rest, self._done_before = " and then ".join(todo[i:]), finals
                return None
            self._last_step = step
            if (final.endswith("?") or (wait and self._failed)) and following:
                finals.append(f'I have not done the rest yet: "{" and ".join(todo[i + 1:]).strip(" .")}".')
            finals.append(final)
            if final.endswith("?") or self._failed:
                break
            self._assume_front(step)
            before = step
        return action_check.join_answers(finals)

    def _assume_front(self, step: str) -> None:
        if not self.op.input.dry_run:
            return
        if self._visit(step) is not None:
            self._assumed_front = {"cls": "google-chrome", "caption": ""}
        elif (app := self._app(step)) is not None:
            ids = quick_commands.find_app(app[0], APP_ALIASES, _scan_desktop_entries)
            self._assumed_front = {"cls": min(ids), "caption": ""}

    def _ready_for(self, before: str) -> bool:
        """Wait until the step before has had its effect. Clicking or typing too soon would hit the old window."""
        if self.op.input.dry_run:
            return True
        parsed = self._app(before)
        call = quick_commands.act_call(before, {"cls": "browser", "caption": ""})
        opens_page = self._visit(before) is not None or (call is not None and call[0] == "open_url")
        if parsed or opens_page:
            ids = quick_commands.find_app(parsed[0], APP_ALIASES, _scan_desktop_entries) if parsed else set()
            deadline = time.monotonic() + APP_START_S
            while True:
                active = next((str(w.get("cls", "")).lower() for w in list_windows() if w.get("active")), "")
                if active and (active in ids or (opens_page and quick_commands.BROWSER.search(active))):
                    break
                if time.monotonic() > deadline or self._stopped(True):
                    return False
                time.sleep(0.05)
        elif call is None and click_target.parse(before) is None:
            return True  # a level or another screen changes nothing that the next step depends on
        started = time.monotonic()
        while time.monotonic() - started < SETTLE_LIMIT_S and not self._stopped(True):
            stamp = self.op.capturer.frame_stamp()
            quiet = time.time() - stamp if stamp is not None else SETTLED_S
            if quiet >= SETTLED_S and time.monotonic() - started >= (1.0 if opens_page else 0.15):
                break
            time.sleep(0.05)
        return True

    @staticmethod
    def _front_window(windows: list[dict[str, Any]]) -> dict[str, Any] | None:
        """The window that the user most likely means on the watched screen."""
        outputs = get_outputs()
        frame = read_stream_frame() if len(outputs) > 1 else None
        watched = find_output(frame, outputs) if frame else None
        here = [w for w in windows if watched is None or w.get("monitor") in ("", None, watched.name)]
        return next((w for w in here if w.get("active")), here[0] if len(here) == 1 else None)

    def _chrome_tab(self) -> str | None:
        """The controllable page that a click request is about, if Chrome is what the user is looking at."""
        target = self._clicks.target
        windows = [w for w in list_windows() if not w.get("minimized")]
        chrome = [w for w in windows if re.search("chrom(e|ium)", str(w.get("cls", "")), re.I)]
        front = self._front_window(windows)
        window = front if front in chrome else chrome[0] if len(chrome) == 1 and target and target.on_page else None
        return tab_in_window(str(window.get("caption", "")), self.cfg.browser.cdp_url) if window else None

    def _click(self, goal: str, log_lines: list[str]) -> str | None:
        """Look for what the user wants clicked, and click it if exactly one thing fits.

        Returns None to leave the request to the model, with what was seen in self._look.
        """
        target = self._clicks.target
        if target is None or action_check.is_vague(goal):
            return None
        two_screens = len(get_outputs()) > 1
        if two_screens and self._screens.may_offer() and (screen := screen_guard.requested_monitor(goal)):
            # Look on the screen that the user named, not on the one that happens to be watched.
            target = click_target.parse(screen_guard.without_screen(goal))
            if target is None or screen_guard.requested_monitor(screen_guard.without_screen(goal)):
                return None
            result, _img = self._run_tool_call(self._tool_call("switch_monitor", {"monitor": screen}), log_lines)
            log_lines.append(f"  <- {result[:220]}")
            if '"ok": true' not in result:
                failures = action_check.Failures()
                failures.add_result("switch_monitor", result)
                return failures.correct("")
            self._clicks.target = target
        if target.spot:
            return self._click_confirmed(target, goal, log_lines)
        if target.opening or target.closing:
            windows = [w for w in list_windows() if not w.get("minimized")]
            if target.exact:  # "open settings" mostly means an app
                front = self._front_window(windows)
                windows = [front] if front else []
            if not any(re.search("chrom|firefox|browser|edge", str(w.get("cls", "")), re.I) for w in windows):
                return None

        said = self._clicks.said
        at_the_end = False
        if target.scroll:
            tc = self._tool_call("scroll", {"clicks": -8, **self._middle_of_screen()})
            before = self.op.last_image
            if self.op.input.dry_run:
                return self._finish(goal, tc, log_lines, "")
            result, _img = self._run_tool_call(tc, log_lines)
            log_lines.append(f"  <- {result[:220]}")
            time.sleep(0.4)  # smooth scrolling
            self.op.capturer.capture()
        found, tool, look = click_target.Found("none"), "", []
        plain = target.button == "left" and not target.double and not any(t.anchor for t in target.tries)
        if plain and (tab := self._chrome_tab()) is not None:
            tc = self._tool_call("browser_get_elements", {"limit": 150, "tab_query": tab})
            result, _img = self._run_tool_call(tc, log_lines)
            log_lines.append(f"  <- {result[:220]}")
            elements = json.loads(result).get("elements") or []
            if target.missing_name and click_target.find(target, click_target.page_items(elements)).kind == "none":
                # The rest of the page. A click there scrolls by itself.
                word = max(click_target.content_words(target.missing_name) or [target.missing_name], key=len)
                tc = self._tool_call("browser_get_elements", {"limit": 150, "tab_query": tab, "filter_text": word})
                result, _img = self._run_tool_call(tc, log_lines)
                log_lines.append(f"  <- {result[:220]}")
                elements = json.loads(result).get("elements") or []
            found, tool = click_target.find(target, click_target.page_items(elements)), "browser_click"
            look = [{"role": "assistant", "content": "", "tool_calls": [tc]}, {"role": "tool", "tool_call_id": tc["id"], "content": click_target.short_page_list(elements)}]
        if found.kind == "none":
            tc = self._tool_call("see_screen", {"region": "full"})
            result, img = self._run_tool_call(tc, log_lines)
            log_lines.append(f"  <- {result[:220]}")
            if img:
                items = click_target.screen_items(self.op.last_elements, said, icons=target.closing)
                if target.closing:
                    items += self._crosses(target, items)
                image = self.op.last_image
                framed = (lambda box: is_framed(image, box)) if isinstance(image, Image.Image) else None
                beside = (lambda box: boxes_beside(image, box)) if isinstance(image, Image.Image) else None
                found, tool = click_target.find(target, items, framed, beside), "click_element"
                look = [
                    {"role": "assistant", "content": "", "tool_calls": [tc]},
                    {"role": "tool", "tool_call_id": tc["id"], "content": click_target.short_screen_list(self.op.last_elements)},
                    self._image_message([img]),
                ]
        log_lines.append(f"  looking for {target.words!r}: {found.kind} {[(i.id, i.label[:40]) for i in found.items[:6]]}")
        if self._stopped(not self.op.input.dry_run):
            raise Cancelled
        if target.scroll and isinstance(before, Image.Image) and isinstance(self.op.last_image, Image.Image):
            at_the_end = compute_frame_delta(before, self.op.last_image) < 0.002
        if found.kind in ("many", "close"):
            self._clicks.asked(found)
            self._show_spot(found.spot)
            question = click_target.which_one(found, getattr(self.op.last_image, "size", (1, 1)), target.closing)
            self.messages += [{"role": "user", "content": goal}, {"role": "assistant", "content": question}]
            return question
        if found.kind == "none" and tool == "click_element" and (name := target.missing_name):
            answer = f'I can\'t find "{name}" on this screen.'
            front = self._front_window([w for w in list_windows() if not w.get("minimized")])
            if not at_the_end and front and re.search("chrom|firefox|browser|edge", str(front.get("cls", "")), re.I):
                self._clicks.asked(click_target.Found("scroll", name=name))
                answer += f" {click_target.SCROLL}"
            elif two_screens and self._screens.may_offer():
                self._screens.asked(said)
                answer += f" {screen_guard.OFFER}"
            if answer.endswith("?"):
                self.messages += [{"role": "user", "content": goal}, {"role": "assistant", "content": answer}]
            return answer
        if found.kind == "none" and (keys := self._browser_button(target, log_lines)):
            return self._finish(goal, self._tool_call("hold_key", {"key": keys}), log_lines, f"I pressed {keys} for that.")
        if found.kind != "one":
            if not target.opening or found.kind == "some":
                self._look = look
            return None

        item = found.items[0]
        if target.ticked is not None and item.checked is target.ticked:
            return f'"{item.label[:60]}" is already {"ticked" if item.checked else "not ticked"}.'
        if found.spot:
            x, y = found.spot
            self._clicks.target = click_target.Target((), words=target.words, spot=found.spot)
            return self._finish(goal, self._tool_call("click_xy", {"x": x, "y": y, "label": target.words}), log_lines, f'I clicked the box beside "{item.label[:60]}".')
        args: dict[str, Any] = {"wp_id": item.id} if tool == "browser_click" else {"element_id": item.id}
        if tool == "click_element" and target.button != "left":
            args["button"] = target.button
        if tool == "click_element" and target.double:
            args["double"] = True
        tc = self._tool_call(tool, args)
        # Aim at the words that were found. The label counts too: it was matched in code, by another name of the same symbol perhaps.
        self._clicks.target = click_target.Target((click_target.Try(found.name), click_target.Try(item.label)), words=found.name)
        same = click_target.key(found.name) == click_target.key(item.label)  # the text that was read often lacks spaces
        label = (found.name if same or item.aim(found.name) is not None else item.label)[:60]
        label = label[:1].upper() + label[1:] if same and item.label[:1].isupper() else label
        return self._finish(goal, tc, log_lines, f'I clicked "{label}".', label)

    def _click_other(self, goal: str, log_lines: list[str]) -> str | None:
        """"No, the other one": the next thing with the same name as what was just clicked."""
        if self._last_click is None or self._was_question or not corrections.other_one(goal):
            return None
        target, (x, y) = self._last_click
        result, img = self._run_tool_call(self._tool_call("see_screen", {"region": "full"}), log_lines)
        log_lines.append(f"  <- {result[:220]}")
        if not img:
            return None
        found = click_target.find(target, click_target.screen_items(self.op.last_elements, self._clicks.said))
        others = [i for i in found.items if i.bbox and not (i.bbox[0] <= x <= i.bbox[2] and i.bbox[1] <= y <= i.bbox[3])]
        if not others:
            return f'I don\'t see another "{target.words}" on this screen.'
        after = [i for i in others if i.bbox and (i.bbox[1], i.bbox[0]) > (y, x)]
        item = (after or others)[0]
        self._clicks.target = target
        tc = self._tool_call("click_element", {"element_id": item.id})
        return self._finish(goal, tc, log_lines, f'I clicked the other "{item.label[:60]}".', item.label[:60])

    def _crosses(self, target: click_target.Target, items: list[click_target.Item]) -> list[click_target.Item]:
        """Drawn crosses beside the words of a notice."""
        image = self.op.last_image
        if not isinstance(image, Image.Image):
            return []
        boxes: set[tuple[int, int, int, int]] = set()
        for x1, y1, x2, y2 in click_target.notice_boxes(target, items)[:4]:
            boxes.update(find_crosses(image, (x1, y1 - 80, image.width, y2 + 80)))
        return [click_target.Item("×", 0, ((b[1] + b[3]) // 48, (b[0] + b[2]) // 2), b) for b in sorted(boxes)]

    def _screen_moved_on(self) -> bool:
        """Whether the screen now differs from the last look. If that cannot be told, it counts as changed."""
        try:
            now, _ms = self.op.capturer.capture()
            return compute_frame_delta(self.op.last_image, now) > 0.01
        except Exception:
            return True

    def _middle_of_screen(self) -> dict[str, int]:
        size = getattr(self.op.last_image, "size", None)
        return {"x": size[0] // 2, "y": size[1] // 2} if isinstance(size, tuple) else {}

    def _show_spot(self, spot: tuple[int, int] | None) -> None:
        """Mark the place that Waypilot asks about. The next look hides the mark first."""
        size = getattr(self.op.last_image, "size", None)
        if spot and isinstance(size, tuple):
            x, y = spot
            mark = ScreenElement(1, "object", "this one?", x, y, (x - 32, y - 32, x + 32, y + 32), 1.0)
            publish_dev_boxes([mark], size, region="question", duration_s=20.0, force=True)

    def _click_confirmed(self, target: click_target.Target, goal: str, log_lines: list[str]) -> str:
        """Click the place that the user said yes to, if it still looks the same."""
        x, y = target.spot or (0, 0)
        before = self._picture_at(x, y)
        result, img = self._run_tool_call(self._tool_call("see_screen", {"region": "full"}), log_lines)
        log_lines.append(f"  <- {result[:220]}")
        after = self._picture_at(x, y)
        if self._stopped(not self.op.input.dry_run):
            raise Cancelled
        if not img or before is None or after is None or before.shape != after.shape or np.abs(before - after).mean() > 12:
            return "The screen has changed since I asked, so nothing was clicked. Please ask again."
        args: dict[str, Any] = {"x": x, "y": y, "label": target.words}
        if target.button != "left":
            args["button"] = target.button
        if target.double:
            args["double"] = True
        return self._finish(goal, self._tool_call("click_xy", args), log_lines, "I clicked it.")

    def _picture_at(self, x: int, y: int, image: Image.Image | None = None) -> np.ndarray | None:
        image = image if image is not None else self.op.last_image
        if not isinstance(image, Image.Image):
            return None
        return np.asarray(image.crop((x - 30, y - 30, x + 30, y + 30)).convert("L"), dtype=np.float32)

    def _browser_button(self, target: click_target.Target, log_lines: list[str]) -> str:
        """The keys for "click the back button", once the keyboard goes to the browser on the watched screen."""
        keys = {"back": "alt+left", "forward": "alt+right", "reload": "f5", "refresh": "f5"}.get(" ".join(click_target.content_words(target.words)), "")
        front = self._front_window([w for w in list_windows() if not w.get("minimized")]) if keys else None
        browser = re.search("chrome|chromium|firefox|browser|edge", str(front.get("cls", "")), re.I) if front else None
        if not front or not browser:
            return ""
        if not front.get("active"):
            result, _img = self._run_tool_call(self._tool_call("focus_window", {"query": browser[0].lower()}), log_lines)
            log_lines.append(f"  <- {result[:220]}")
            if '"ok": true' not in result or '"verified": false' in result:
                return ""
        return keys

    def _finish(self, goal: str, tc: dict[str, Any], log_lines: list[str], done: str, label: str = "") -> str:
        """Carry out the one action of a click request and word the answer."""
        tool, args = tc["function"]["name"], json.loads(tc["function"]["arguments"])
        result, _img = self._run_tool_call(tc, log_lines)
        log_lines.append(f"  <- {result[:220]}")
        failures = action_check.Failures()
        failures.add_result(tool, result)
        data = json.loads(result)
        self._failed = bool(data.get("error"))
        if tool in ("click_element", "click_xy") and not self._failed and self._clicks.target is not None:
            spot = (data.get("x", args.get("x")), data.get("y", args.get("y")))
            self._last_click = (self._clicks.target, (int(spot[0]), int(spot[1]))) if None not in spot else None
        if '"dry_run": true' in result:
            final = action_check.dry_run_answer([action_check.would_do(tool, {**args, "label": label or args.get("label")})])
        else:
            final = failures.correct(done)
        self.messages += [
            {"role": "user", "content": goal},
            {"role": "assistant", "content": "", "tool_calls": [tc]},
            {"role": "tool", "tool_call_id": tc["id"], "content": result},
            {"role": "assistant", "content": final},
        ]
        return final

    @staticmethod
    def _tool_call(tool: str, args: dict[str, Any]) -> dict[str, Any]:
        return {"id": f"quick{time.monotonic_ns()}", "type": "function", "function": {"name": tool, "arguments": json.dumps(args)}}

    @staticmethod
    def _image_message(images: list[str]) -> dict[str, Any]:
        parts: list[dict[str, Any]] = [
            {"type": "text", "text": "Here is the annotated Set-of-Marks image with cyan NPU boxes, green OCR text boxes, red click dots, and both Top X & Left Y pixel rulers + grid. Execute the next action."}
        ]
        parts += [{"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}} for b64 in images]
        return {"role": "user", "content": parts}

    def _answer_directly(self, goal: str, log_lines: list[str]) -> str | None:
        """Handle the few requests that must not depend on the model. Returns None for all others."""
        before, was_question, own = self._before_question, self._was_question, self._own_question
        history = list(self.messages)
        final = self._run_confirmed(goal, log_lines) or self._take_steps(goal, self._from_voice, log_lines)
        if final is None and self._rest:
            return None
        if final is None:
            final = self._click_other(goal, log_lines) or self._quick_command(goal, log_lines) or self._click(goal, log_lines)
            if final is not None and not (action_check.is_bare_yes(goal) or corrections.other_one(goal)):
                self._last_step = goal
        if final is not None:
            self._was_action = True
            self._was_question = self._own_question = final.endswith("?")
            self._before_question = history if self._was_question else None
            self._prune_history()
            return final
        final = ""
        keys = self._closing.confirmed_keys() or front_window_keys(goal)
        if keys:
            tc = {"function": {"name": "hold_key", "arguments": {"key": keys}}}
            result, _img = self._run_tool_call(tc, log_lines)
            log_lines.append(f"  <- {result[:220]}")
            failures = action_check.Failures()
            failures.add_result("hold_key", result, self._closing.question)
            if '"dry_run": true' in result:
                final = action_check.dry_run_answer([action_check.would_do("hold_key", {"key": keys})])
            else:
                final = failures.correct(f"I pressed {keys} to close it.")
        elif action_check.is_never_mind(goal) or (action_check.is_bare_no(goal) and (own or not was_question)):
            final = action_check.LEFT_ALONE
        elif action_check.is_bare_yes(goal) and not was_question:
            final = action_check.NOT_ASKED
        if not final:
            return None

        self._was_action = bool(keys)
        self._was_question = self._own_question = final.endswith("?")
        self._before_question = history if self._was_question else None
        if self._was_question:
            self.messages += [{"role": "user", "content": goal}, {"role": "assistant", "content": final}]
        elif was_question and before is not None:
            self.messages = list(before)  # the question is settled, so it must not influence the next command
        return final

    def run_goal(self, goal: str, execute: bool, max_turns: int | None = None, from_voice: bool = False,
                 utterance: str = "") -> dict[str, Any]:
        execute = execute and live_execution_allowed()
        # Interrupt any previous task and spoken TTS immediately
        cancel = self._supersede()
        with self._run_lock:
            self._active_cancel = cancel
            self._busy = True
            t_start = time.perf_counter()
            log_lines: list[str] = []
            turns_used = 0
            history_before: list[dict[str, Any]] | None = None
            reminder: dict[str, Any] | None = None
            self._deadline = time.monotonic() + self.cfg.llm.max_seconds

            completed = False

            def _result(ok: bool, final: str) -> dict[str, Any]:
                nonlocal completed
                completed = ok
                return {
                    "ok": ok,
                    "final": final,
                    "turns": turns_used,
                    "elapsed_ms": round((time.perf_counter() - t_start) * 1000.0, 1),
                    "log": "\n".join(log_lines),
                }

            try:
                if is_emergency_stopped() and execute:
                    msg = "Blocked: Emergency Stop is active (press ⌃⌥U to resume)."
                    publish_toast(msg, level="danger", duration_s=4.0)
                    self._clear_context()
                    return _result(False, msg)
                if cancel.is_set():
                    raise Cancelled  # replaced while waiting for the previous request to end

                self._prepare_context(execute)
                self.op.screen_map.stop()
                self._from_voice, self._utterance = from_voice, utterance
                self._confirmed_run, self._to_run, self._run_question = self._to_run, None, ""
                self._read_back = self._typed = self._may_run = False
                self._assumed_front, self._rest, self._done_before = None, "", []
                if execute:
                    self._hands.watch()
                if not self._last_step and not self._was_question and corrections.needs_context(goal):
                    question = "What would you like me to do? Please repeat the full command."
                    self._tell(question, from_voice, ok=True)
                    return _result(True, question)
                if not self._was_question and (fixed := corrections.rewrite(goal, self._last_step)):
                    log_lines.append(f"  {goal!r} corrects {self._last_step!r}: {fixed!r}")
                    goal = fixed
                to_send, self._to_send = self._to_send, None
                self._said = self._left = goal
                if to_send and _RUN_IT.match(goal):
                    goal, self._said, window = to_send
                    self._left, self._read_back, self._was_question = goal, True, False
                    if get_active_window().get("id") != window.get("id") and execute:
                        raise NotSent("Another window is in front now, so I typed nothing. Please say it again.")
                    if self._before_question is not None:
                        self.messages = list(self._before_question)
                self._new_request(goal, from_voice)
                self._look = []
                self._level_reports = []
                direct = None
                if (earlier := self._screens.confirmed_request()) and action_check.is_bare_yes(goal):
                    res = switch_monitor("other")
                    log_lines.append(f"  -> switch_monitor(other), confirmed by {goal!r}\n  <- {json.dumps(res)[:220]}")
                    if self._before_question is not None:
                        self.messages = list(self._before_question)
                    if res.get("ok"):
                        # Now do what was asked for before the question, on the other screen.
                        goal = self._said = earlier
                        self._was_action = self._was_question = False
                        self._new_request(goal, from_voice)
                        self._screens.record_switch()
                        direct = self._answer_directly(goal, log_lines)
                    else:
                        failures = action_check.Failures()
                        failures.add_result("switch_monitor", json.dumps(res))
                        self._was_question = self._own_question = False
                        direct = failures.correct("")
                else:
                    direct = self._answer_directly(goal, log_lines)
                if direct is not None:
                    log_lines[:0] = [f"[Waypilot] goal={goal!r} execute={execute} from_voice={from_voice} (without the model)"]
                    log_lines.append(f"FINAL: {direct}")
                    self._tell(direct, from_voice, ok=True)
                    return _result(True, direct)
                if self._rest:
                    goal = self._left = self._rest
                    self._new_request(goal, from_voice)
                self._last_step = goal
                tools_used = 0
                wants_action = action_check.asks_for_action(goal, self._was_action, self._was_question)
                note = action_check.note_for(goal, wants_action)
                self._was_action, self._was_question = wants_action, False
                failures = action_check.Failures()
                really_done = informed = False
                simulated: list[str] = []
                acted = False
                turns_limit = max_turns or self.cfg.llm.max_turns
                self._prune_history()
                history_before = list(self.messages)
                ctx_parts = [p for p in (
                    get_window_context_line(),
                    format_memory_context(),
                    "" if execute else DRY_RUN_NOTE,
                    VOICE_NOTE if from_voice else "",
                    note,
                    f"[Already done] {action_check.join_answers(self._done_before)} Now do only what is left." if self._done_before else "",
                ) if p]
                user_content = ("\n".join(ctx_parts) + f"\nUser request: {goal}") if ctx_parts else goal
                user_msg = {"role": "user", "content": user_content}
                self.messages += [user_msg, *self._look]
                retried = False
                log_lines.append(f"[Waypilot] goal={goal!r} execute={execute} from_voice={from_voice} history_msgs={len(self.messages)}")
                for cp in ctx_parts:
                    log_lines.append(f"  {cp}")

                final_txt = ""
                for turn in range(1, turns_limit + 1):
                    if self._stopped(execute):
                        raise Cancelled
                    if time.monotonic() > self._deadline:
                        raise OutOfTime
                    turns_used = turn
                    t0 = time.perf_counter()
                    msg = self._ask_llm(execute, log_lines)
                    llm_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    self.messages.append(msg)
                    if llm_ms > LOOK_EXPIRES_SECONDS * 1000 and self._screen_moved_on():
                        self._clicks.changed()
                        log_lines.append("  the screen changed during the wait, so a click needs a new look")

                    tool_calls = msg.get("tool_calls") or []
                    if not tool_calls:
                        final_txt = (msg.get("content") or "").strip()
                        if not final_txt:
                            log_lines.append(f"[Turn {turn} | {llm_ms} ms] empty reply")
                            raise RuntimeError("the model gave no answer. Please try again.")
                        if not acted and not wants_action and action_check.claims_action(goal, final_txt, tools_used > 0):
                            self._was_action = wants_action = True
                        if wants_action and not acted:
                            if action_check.is_vague(goal) and not final_txt.endswith("?"):
                                final_txt = action_check.WHICH_ONE
                                self.messages[-1] = {"role": "assistant", "content": final_txt}
                                break
                            question = action_check.is_only_a_question(final_txt)
                            not_there = bool(self._look) and action_check.says_it_is_not_there(final_txt)
                            if not retried and turn < turns_limit and not question and not not_there:
                                retried = True
                                if tools_used == 0 and action_check.stands_alone(goal):
                                    # Something in the conversation makes the model answer instead of act,
                                    # and would do so for every later command. Start again without it.
                                    log_lines.append(f"[Turn {turn} | {llm_ms} ms] answered without acting, starting afresh: {final_txt}")
                                    history_before = self.messages[:1]
                                    self.messages = [*history_before, user_msg, *self._look]
                                else:
                                    log_lines.append(f"[Turn {turn} | {llm_ms} ms] answered without acting: {final_txt}")
                                    reminder = {"role": "user", "content": action_check.reminder(final_txt)}
                                    self.messages[-1] = reminder  # in place of the answer, which must not be copied later
                                final_txt = ""
                                continue
                            final_txt = action_check.honest(final_txt, looked=tools_used > 0)
                            if question:
                                self.messages[-1] = {"role": "assistant", "content": final_txt}
                            else:
                                # "I did not do that" in the history would be copied for the next command.
                                self.messages = self.messages[:1]
                        log_lines.append(f"[Turn {turn} | {llm_ms} ms] answer: {final_txt}")
                        break

                    log_lines.append(f"[Turn {turn} | {llm_ms} ms] {len(tool_calls)} tool call(s):")
                    pending_images: list[str] = []
                    for tc in tool_calls:
                        if self._stopped(execute):
                            raise Cancelled
                        result, img_b64 = self._run_tool_call(tc, log_lines)
                        tools_used += 1
                        tool = tc["function"]["name"]
                        asks = {"set_level": self._levels, "hold_key": self._closing, "run_reflex_procedure": self._closing}.get(tool)
                        if '"not_asked": true' in result:
                            if wants_action:
                                failures.add_result(tool, result, screen_guard.QUESTION)
                        else:
                            failures.add_result(tool, result, self._run_question or (asks.question if asks else ""))
                        if tool not in action_check.LOOKING:
                            acted = True
                            really_done = really_done or '"ok": true' in result and '"dry_run": true' not in result
                        elif tool not in ("see_screen", "zoom_region", "get_screen_state", "list_windows", "browser_get_elements"):
                            informed = True
                        log_lines.append(f"  <- {result[:220]}{'...' if len(result) > 220 else ''}")
                        if '"dry_run": true' in result:
                            raw = tc["function"].get("arguments") or {}
                            args = json.loads(raw) if isinstance(raw, str) else raw
                            simulated.append(action_check.would_do(tool, {**args, "label": json.loads(result).get("clicked")}))
                        self.messages.append({"role": "tool", "tool_call_id": tc["id"], "content": result})
                        if img_b64:
                            pending_images.append(img_b64)

                    if self._clicks.question:
                        final_txt = self._clicks.question
                        if (spot := self._clicks.asked_spot) and isinstance(self.op.last_image, Image.Image):
                            self._clicks.move_spot(icon_middle(self.op.last_image, spot))  # the model is often a little off
                        self._show_spot(self._clicks.asked_spot)
                        self.messages.append({"role": "assistant", "content": final_txt})
                        log_lines.append(f"  asked first: {final_txt}")
                        break
                    if pending_images:
                        self.messages.append(self._image_message(pending_images))

                finished = bool(final_txt)
                if not finished:
                    final_txt = f"I stopped after {turns_used} steps without finishing. Say \"continue\" to let me go on."
                    self.messages.append({"role": "assistant", "content": final_txt})
                    log_lines.append(f"[Turn limit] {final_txt}")
                if finished and not self._clicks.question and (corrected := failures.correct(final_txt)) != final_txt:
                    final_txt = corrected
                    if self.messages[-1]["role"] == "assistant":
                        self.messages[-1] = {"role": "assistant", "content": final_txt}
                if self._level_reports:
                    # Old and new values from KDE itself, so that a misheard number is noticed.
                    report = " ".join(self._level_reports)
                    final_txt = report if finished and tools_used == len(self._level_reports) else f"{report} {final_txt}"
                if simulated:
                    # The model's own words are only needed for what else it did or found out.
                    keep = really_done or informed or not finished or final_txt.endswith("?")
                    final_txt = action_check.dry_run_answer(simulated, final_txt if keep else "")
                    if self.messages[-1]["role"] == "assistant":
                        self.messages[-1] = {"role": "assistant", "content": final_txt}
                if len(get_outputs()) > 1 and screen_guard.offers_other_screen(final_txt):
                    # The model asked in its own words. A yes or no must work just the same.
                    final_txt = screen_guard.QUESTION
                    if self.messages[-1]["role"] == "assistant":
                        self.messages[-1] = {"role": "assistant", "content": final_txt}
                if self._done_before:
                    final_txt = action_check.join_answers([*self._done_before, final_txt])
                self._was_question = final_txt.endswith("?")
                if final_txt.endswith(screen_guard.QUESTION):
                    self._screens.asked()
                own = tuple(q for q in (action_check.WHICH_ONE, screen_guard.QUESTION, self._clicks.question, self._run_question) if q)
                self._own_question = final_txt.endswith(own) or final_txt.startswith("Nothing was c")
                self._before_question = history_before if self._was_question else None
                log_lines.append(f"FINAL: {final_txt}")
                self._tell(final_txt, from_voice, ok=finished)
                self._prune_history()
                return _result(finished, final_txt)
            except Cancelled as ex:
                if history_before is not None:
                    self.messages = self._close_open_turn(self.messages)
                if isinstance(ex, NotSent):
                    log_lines.append(f"Not sent: {ex}")
                    if str(ex).endswith("?"):
                        self._was_action = self._was_question = self._own_question = True
                        self._before_question = None
                        self._tell(str(ex), from_voice, ok=True)
                        return _result(True, str(ex))
                    if str(ex):
                        publish_toast(str(ex), level="ok", duration_s=answer_seconds(str(ex)))
                    return _result(False, str(ex) or "Interrupted.")
                log_lines.append("Interrupted.")
                if not is_emergency_stopped():  # keep the stop message on screen
                    publish_toast("Interrupted", level="ok", duration_s=2.5)
                return _result(False, "Interrupted.")
            except OutOfTime:
                self.messages = self._close_open_turn(self.messages, "Stopped: out of time.")
                final_txt = f"I stopped because this took longer than {self.cfg.llm.max_seconds:.0f} seconds. It may be only partly done."
                log_lines.append(final_txt)
                self._tell(final_txt, from_voice, ok=False)
                return _result(False, final_txt)
            except Exception as ex:
                # Forget this request. Whatever the model server refused would otherwise be
                # sent again with every later command, which would then fail too.
                if history_before is not None:
                    self.messages = history_before
                err = f"Waypilot error: {ex}"
                log_lines.append(err)
                self._tell(err, from_voice, ok=False, spoken="Sorry, that didn't work. The reason is on your screen.")
                return _result(False, err)
            finally:
                if reminder is not None:
                    self.messages = [m for m in self.messages if m is not reminder]
                self._hands.release()
                self._busy = False
                timeline.note(utterance, "done")
                self._write_logs(t_start, execute, from_voice, turns_used, completed)
                trace.write("\n".join([f"[request] {goal!r} execute={execute} from_voice={from_voice} ok={completed}", *log_lines]))

    def _tell(self, text: str, from_voice: bool, ok: bool, spoken: str | None = None) -> None:
        """Show the outcome, and say it aloud if the request was spoken. Failures stay on screen longer."""
        kind = PROBLEM if not ok else QUESTION if text.rstrip().endswith("?") else ANSWER
        publish_toast(
            text, level="ok" if ok else "danger", duration_s=answer_seconds(text) if ok else 15.0,
            kind=kind, dry_run=self.op.input.dry_run,
        )
        wanted = self.cfg.voice.tts_always or (from_voice and self.cfg.voice.tts_on_voice)
        if wanted and not self._active_cancel.is_set() and not is_emergency_stopped():
            self.tts.speak_async(spoken or text)

    @staticmethod
    def _close_open_turn(messages: list[dict[str, Any]], note: str = "Interrupted by the user.") -> list[dict[str, Any]]:
        """End an interrupted turn cleanly: a tool call without a result makes the history invalid."""
        answered = {m.get("tool_call_id") for m in messages if m.get("role") == "tool"}
        out = list(messages)
        for m in messages:
            for tc in m.get("tool_calls") or []:
                if tc["id"] not in answered:
                    out.append({"role": "tool", "tool_call_id": tc["id"], "content": '{"error": "not run: the request was stopped"}'})
        out.append({"role": "assistant", "content": note})
        return out

    @staticmethod
    def _write_logs(started: float, execute: bool, voice: bool, turns: int, ok: bool, *, early: bool = False) -> None:
        # The detailed tool trace belongs to the caller only. Never parse it for log fields.
        text = json.dumps({
            "at": time.strftime("%Y-%m-%d %H:%M:%S"), "execute": execute, "voice": voice,
            "early": early, "turns": turns, "ok": ok,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }) + "\n"
        try:
            LOG_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            private_text(LOG_FILE, text)
            if HISTORY_LOG_FILE.is_file() and HISTORY_LOG_FILE.stat().st_size > HISTORY_LOG_MAX_BYTES:
                with private_stream(HISTORY_LOG_FILE, append=True):
                    HISTORY_LOG_FILE.replace(HISTORY_LOG_FILE.with_suffix(".log.1"))
            with private_stream(HISTORY_LOG_FILE, append=True) as fh:
                fh.write(text.encode("utf-8"))
        except OSError as ex:
            print(f"[agentd] could not write the run log: {ex}", file=sys.stderr, flush=True)


def send_daemon_request(payload: dict[str, Any], timeout_s: float = 120.0, wait_reply: bool = True) -> dict[str, Any] | None:
    """Send a JSON command to waypilot-agentd over Unix socket. Returns None if daemon offline."""
    if not SOCKET_PATH.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout_s)
            s.connect(str(SOCKET_PATH))
            s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            if not wait_reply:
                return {"ok": True, "dispatched": True}
            chunks: list[bytes] = []
            while True:
                data = s.recv(65536)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
            raw = b"".join(chunks).decode("utf-8").strip()
            return json.loads(raw) if raw else {"ok": False, "error": "empty reply"}
    except OSError:
        return None


def serve_forever() -> None:
    engine = WarmAgentEngine()
    SOCKET_PATH.unlink(missing_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(SOCKET_PATH))
    os.chmod(SOCKET_PATH, 0o600)
    srv.listen(16)
    srv.settimeout(0.5)

    stop_flag = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop_flag.set())
    signal.signal(signal.SIGTERM, lambda *_: stop_flag.set())

    print(f"[agentd] Waypilot warm daemon listening on {SOCKET_PATH}", flush=True)
    print(f"[agentd] model={engine.cfg.llm.model} npu_connected={engine.op.parser.npu_detector_connected}", flush=True)

    def _handle_conn(conn: socket.socket) -> None:
        try:
            conn.settimeout(10.0)
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            if not buf.strip():
                return
            req = json.loads(buf.decode("utf-8").strip())
            cmd = req.get("cmd")
            if cmd == "ping":
                reply = {
                    "ok": True,
                    "busy": engine._busy,
                    "turns_in_memory": len(engine.messages) - 1,
                    "npu_connected": engine.op.parser.npu_detector_connected,
                    "model": engine.cfg.llm.model,
                }
            elif cmd == "reset":
                engine.reset_memory()
                publish_toast("Conversation forgotten", level="ok", duration_s=2.5)
                reply = {"ok": True}
            elif cmd == "cancel":
                engine.cancel()
                reply = {"ok": True}
            elif cmd == "say":
                if engine.cfg.voice.tts_on_voice:
                    engine.tts.speak_async(str(req.get("text", "")))
                reply = {"ok": True}
            elif cmd == "listen":
                engine.listen(bool(req.get("on", True)))
                reply = {"ok": True}
            elif cmd == "early":
                reply = engine.run_early(str(req.get("step", "")), str(req.get("utterance", "")), bool(req.get("execute", False)))
            elif cmd == "stop_tts":
                engine.stop_tts()
                reply = {"ok": True}
            elif cmd == "dev_toggle":
                wanted = req.get("enabled")
                new_state = (not is_dev_overlay_enabled()) if wanted is None else bool(wanted)
                set_dev_overlay(new_state, clear_boxes=not new_state)
                scan_res = None
                if new_state and req.get("scan", True):
                    scan_res = engine.dev_scan(region=str(req.get("region", "full")), duration_s=float(req.get("duration_s", 20.0)))
                reply = {"ok": True, "dev_mode": new_state, "scan": scan_res}
            elif cmd == "dev_scan":
                reply = engine.dev_scan(
                    region=str(req.get("region", "full")),
                    duration_s=float(req.get("duration_s", 15.0)),
                    include_ocr=bool(req.get("include_ocr", True)),
                )
            elif cmd == "run_workflow":
                reply = engine.run_saved_workflow(
                    name=str(req.get("name", "")),
                    execute=bool(req.get("execute", False)),
                )
            elif cmd == "ask":
                reply = engine.run_goal(
                    goal=str(req.get("goal", "")),
                    execute=bool(req.get("execute", False)),
                    max_turns=req.get("max_turns"),
                    from_voice=bool(req.get("from_voice", False)),
                    utterance=str(req.get("utterance", "")),
                )
            else:
                reply = {"ok": False, "error": f"unknown cmd: {cmd!r}"}
            try:
                conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
            except OSError:
                pass
        except Exception as ex:
            try:
                conn.sendall((json.dumps({"ok": False, "error": str(ex)}) + "\n").encode("utf-8"))
            except OSError:
                pass
        finally:
            conn.close()

    try:
        while not stop_flag.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            threading.Thread(target=_handle_conn, args=(conn,), daemon=True).start()
    finally:
        srv.close()
        SOCKET_PATH.unlink(missing_ok=True)


if __name__ == "__main__":
    serve_forever()
