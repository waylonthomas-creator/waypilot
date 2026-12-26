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
import signal
import socket
import threading
import time
from pathlib import Path
from typing import Any

import httpx

from waypilot.browser_cdp import (
    browser_click,
    browser_fill,
    browser_get_elements,
    browser_list_tabs,
    browser_navigate,
    browser_read_page,
    browser_switch_tab,
)
from waypilot.capture import compute_frame_delta
from waypilot.config import live_execution_allowed, load_config
from waypilot.control_bus import (
    is_dev_overlay_enabled,
    is_emergency_stopped,
    publish_toast,
    set_dev_overlay,
)
from waypilot.desktop_ops import focus_window, get_window_context_line, launch_app, list_windows, open_url, show_desktop
from waypilot.flm_vision_client import FlmVisionClient
from waypilot.memory_store import find_recent_files, forget_fact, format_memory_context, read_clipboard, remember_fact
from waypilot.qwen4_agent import _render_som_image, _render_zoom_image, _to_bool
from waypilot.reflex_engine import ThreeSpeedOperator
from waypilot.voice_tts import LocalVoiceTTS
from waypilot.workflows import delete_workflow, list_workflows, run_workflow, save_workflow

SOCKET_PATH = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "waypilot-agentd.sock"
LOG_FILE = Path.home() / ".cache" / "waypilot" / "last_agent_run.log"

AGENT_SYSTEM_PROMPT = """You are Waypilot, a fast, smooth local Linux KDE desktop co-pilot on Qwen4-35B-A3B.

Choose the fastest tool for each job:
1. OS-NATIVE REFLEX FIRST (5-50 ms — prefer over clicking icons!):
   - Open an app -> `launch_app(query="chrome" | "files" | "terminal" | "settings" | ...)`
   - Switch to an open app -> check the auto-injected `[Desktop Context]` (or call `list_windows()`) and call `focus_window(query=...)`
   - Open a website -> `open_url(url="https://...")`
   - Enter text / URLs / symbols -> `paste_text(text="...")` (terminal-aware: Ctrl+Shift+V in Konsole/terminals, Ctrl+V in GUI apps!)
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
   - Prefer `click_element(id)` whenever a cyan or green box's red dot sits on your target; otherwise read exact X from the top ruler and Y from the left ruler and call `click_xy(x, y)`.
   - For **tiny links, checkboxes, or dense buttons** -> call `zoom_region(x, y, size=640)` for a sharp 1:1 crop with X & Y rulers.
6. VERIFY & ADAPT:
   - Actions return `screen_changed` (`frame_delta`). If a click had `screen_changed: false` when you expected a reaction, call `see_screen` once and retry accurately.
7. Keep final responses concise (1-2 short natural sentences — voice commands may be spoken aloud) and stop as soon as the goal is done."""

DAEMON_TOOLS_SCHEMA: list[dict[str, Any]] = [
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
                    "press_enter": {"type": "boolean", "default": False},
                },
                "required": ["text"],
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
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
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
            "description": "Execute a compiled-once sequence of steps at native NPU+CPU speed without per-step LLM calls.",
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {"type": "array", "items": {"type": "object"}},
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
        self.messages: list[dict[str, Any]] = [{"role": "system", "content": AGENT_SYSTEM_PROMPT}]
        self._run_lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._busy = False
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

    def reset_memory(self) -> None:
        self._cancel_event.set()
        self.tts.stop_speaking()
        with self._run_lock:
            self.messages = [{"role": "system", "content": AGENT_SYSTEM_PROMPT}]
            self._cancel_event.clear()

    def cancel(self) -> None:
        self._cancel_event.set()
        self.tts.stop_speaking()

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

    def _verify_visual_change(self, before_img) -> dict[str, Any]:
        """Quick 3 ms PipeWire check after an action to verify the screen actually reacted."""
        if self.op.input.dry_run or before_img is None:
            return {}
        time.sleep(0.14)
        after_pw = self.op.capturer._try_pipewire_shm()
        if after_pw is None:
            return {}
        after_img, _ = after_pw
        delta = round(compute_frame_delta(before_img, after_img), 4)
        return {"screen_changed": delta >= 0.002, "frame_delta": delta}

    def _dispatch(self, name: str, args: dict[str, Any]) -> tuple[str, str | None]:
        # Reconnect NPU sidecar automatically if it was started after daemon boot
        if name in ("see_screen", "zoom_region", "get_screen_state") and self.op.parser.detector is not None and not self.op.parser.npu_detector_connected:
            self.op.parser.npu_detector_connected = self.op.parser.detector.connect()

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
            )
            res.update(self._verify_visual_change(before_img))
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
            res.update(self._verify_visual_change(before_img))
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
            res.update(self._verify_visual_change(before_img))
            return json.dumps(res), None

        if name == "drag":
            before = self.op.capturer._try_pipewire_shm()
            before_img = before[0] if before else self.op.last_image
            rec = self.op.input.drag_abs(
                int(args["x1"]), int(args["y1"]), int(args["x2"]), int(args["y2"]),
                duration_ms=int(args.get("duration_ms", 260)),
            )
            res = {"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}
            res.update(self._verify_visual_change(before_img))
            return json.dumps(res), None

        if name == "paste_text":
            rec = self.op.input.paste_text(str(args["text"]))
            if _to_bool(args.get("press_enter"), False):
                time.sleep(0.04)
                self.op.input.hold_key("enter", hold_ms=40)
            return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}), None

        if name == "type_text":
            rec = self.op.input.type_text(str(args["text"]))
            return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}), None

        if name == "hold_key":
            before = self.op.capturer._try_pipewire_shm()
            before_img = before[0] if before else self.op.last_image
            rec = self.op.input.hold_key(str(args["key"]), hold_ms=int(args.get("hold_ms", 60)))
            res = {"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}
            res.update(self._verify_visual_change(before_img))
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
                return json.dumps({"ok": True, "dry_run": True, "would_browser_click": int(args["wp_id"])}), None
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
                    cancel_event=self._cancel_event,
                )
            ), None

        if name == "delete_workflow":
            return json.dumps(delete_workflow(str(args["name"]))), None

        return json.dumps({"error": f"Unknown tool: {name}"}), None

    def dev_scan(self, region: str = "full", duration_s: float = 15.0, include_ocr: bool = True) -> dict[str, Any]:
        """Run an instant NPU 640 + RapidOCR scan and render clickable boxes onto the live desktop overlay."""
        with self._run_lock:
            if self.op.parser.detector is not None and not self.op.parser.npu_detector_connected:
                self.op.parser.npu_detector_connected = self.op.parser.detector.connect()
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
        self._cancel_event.set()
        self.tts.stop_speaking()
        with self._run_lock:
            self._cancel_event.clear()
            self._busy = True
            try:
                if execute and is_emergency_stopped():
                    msg = "Blocked: Emergency Stop is active (press ⌃⌥R to resume)."
                    publish_toast(msg, level="danger", duration_s=4.0)
                    return {"ok": False, "error": msg}
                return run_workflow(
                    name,
                    self.op,
                    dry_run=not execute,
                    cdp_url=self.cfg.browser.cdp_url,
                    cancel_event=self._cancel_event,
                )
            finally:
                self._busy = False

    def run_goal(self, goal: str, execute: bool, max_turns: int | None = None, from_voice: bool = False) -> dict[str, Any]:
        execute = execute and live_execution_allowed()
        # Interrupt any previous task and spoken TTS immediately
        self._cancel_event.set()
        self.tts.stop_speaking()
        with self._run_lock:
            self._cancel_event.clear()
            self._busy = True
            t_start = time.perf_counter()
            log_lines: list[str] = []

            try:
                if is_emergency_stopped() and execute:
                    msg = "Blocked: Emergency Stop is active (press ⌃⌥R to resume)."
                    publish_toast(msg, level="danger", duration_s=4.0)
                    return {"ok": False, "final": msg, "turns": 0, "elapsed_ms": 0.0}

                self.op.input.dry_run = not execute
                turns_limit = max_turns or self.cfg.llm.max_turns
                self._prune_history()
                ctx_parts = [p for p in (get_window_context_line(), format_memory_context()) if p]
                user_content = ("\n".join(ctx_parts) + f"\nUser request: {goal}") if ctx_parts else goal
                self.messages.append({"role": "user", "content": user_content})
                log_lines.append(f"[Waypilot] goal={goal!r} execute={execute} from_voice={from_voice} history_msgs={len(self.messages)}")
                for cp in ctx_parts:
                    log_lines.append(f"  {cp}")

                final_txt = ""
                turns_used = 0
                for turn in range(1, turns_limit + 1):
                    if self._cancel_event.is_set() or (execute and is_emergency_stopped()):
                        final_txt = "Interrupted."
                        publish_toast("Waypilot interrupted", level="info", duration_s=2.5)
                        break

                    turns_used = turn
                    t0 = time.perf_counter()
                    resp = self.http.post(
                        self.cfg.llm.api_url,
                        json={
                            "model": self.cfg.llm.model,
                            "messages": self.messages,
                            "tools": DAEMON_TOOLS_SCHEMA,
                            "temperature": self.cfg.llm.temperature,
                            "max_tokens": 1536,
                        },
                    )
                    resp.raise_for_status()
                    msg = resp.json()["choices"][0]["message"]
                    llm_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                    self.messages.append(msg)

                    tool_calls = msg.get("tool_calls") or []
                    if not tool_calls:
                        final_txt = (msg.get("content") or "").strip()
                        if not final_txt and msg.get("reasoning_content"):
                            final_txt = str(msg["reasoning_content"]).strip().splitlines()[-1][:220]
                        log_lines.append(f"[Turn {turn} | {llm_ms} ms] FINAL: {final_txt}")
                        if final_txt:
                            publish_toast(f"Waypilot: {final_txt}", level="ok", duration_s=5.5)
                            should_speak = self.cfg.voice.tts_always or (from_voice and self.cfg.voice.tts_on_voice)
                            if should_speak and not self._cancel_event.is_set():
                                self.tts.speak_async(final_txt)
                        break

                    log_lines.append(f"[Turn {turn} | {llm_ms} ms] {len(tool_calls)} tool call(s):")
                    pending_images: list[tuple[str, str]] = []
                    for tc in tool_calls:
                        if self._cancel_event.is_set() or (execute and is_emergency_stopped()):
                            break
                        fn = tc["function"]["name"]
                        raw_args = tc["function"].get("arguments") or "{}"
                        parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        log_lines.append(f"  -> {fn}({parsed_args})")
                        publish_toast(f"Waypilot -> {fn}({json.dumps(parsed_args)[:70]})", level="info", duration_s=3.5)
                        try:
                            result, img_b64 = self._dispatch(fn, parsed_args)
                        except Exception as ex:
                            result, img_b64 = json.dumps({"error": str(ex)}), None
                        log_lines.append(f"  <- {result[:220]}{'...' if len(result) > 220 else ''}")
                        self.messages.append({
                            "role": "tool",
                            "tool_call_id": tc["id"],
                            "content": result,
                        })
                        if img_b64:
                            pending_images.append((fn, img_b64))

                    if pending_images:
                        parts: list[dict[str, Any]] = [
                            {"type": "text", "text": "Here is the annotated Set-of-Marks image with cyan NPU boxes, green OCR text boxes, red click dots, and both Top X & Left Y pixel rulers + grid. Execute the next action."}
                        ]
                        for _fn, b64 in pending_images:
                            parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
                        self.messages.append({"role": "user", "content": parts})

                elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
                self._prune_history()
                return {
                    "ok": True,
                    "final": final_txt,
                    "turns": turns_used,
                    "elapsed_ms": elapsed_ms,
                    "log": "\n".join(log_lines),
                }
            except Exception as ex:
                err = f"Waypilot error: {ex}"
                log_lines.append(err)
                publish_toast(err, level="danger", duration_s=5.0)
                return {"ok": False, "final": err, "turns": 0, "elapsed_ms": round((time.perf_counter() - t_start) * 1000.0, 1), "log": "\n".join(log_lines)}
            finally:
                self._busy = False
                try:
                    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
                    LOG_FILE.write_text("\n".join(log_lines) + "\n", encoding="utf-8")
                except Exception:
                    pass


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
                publish_toast("Waypilot memory cleared", level="info", duration_s=2.5)
                reply = {"ok": True}
            elif cmd == "cancel":
                engine.cancel()
                reply = {"ok": True}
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
