"""System prompt and OpenAI function-calling tool schemas for `waypilot-agentd`."""
from __future__ import annotations

from typing import Any

from waypilot.reflex_engine import REFLEX_STEP_FIELDS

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
   - To wait for something (a download, a page, a button) -> `wait_for_text(text="Complete")`, or `gone=true` for words such as "Uploading" that go away. Use words that stand on the screen, and never call see_screen again and again instead. "Tell me when the download is done" is such a wait too: a file name is there from the start, so use words that are there only while it runs (gone=true) or only when it is finished. Nothing watches after your answer.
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
            "description": "Wait until these words can be read on the screen, or with gone=true until they are gone. Not a file name or a title that is there all the time. Look again before you click.",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "A few words exactly as they stand on the screen"},
                    "gone": {"type": "boolean", "default": False},
                    "timeout_s": {"type": "number", "default": 120, "description": "At most 600, which suits downloads"},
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
