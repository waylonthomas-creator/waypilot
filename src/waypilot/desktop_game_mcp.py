#!/usr/bin/env python3
"""Local MCP Server for 3-Speed Desktop & Game Control (XDNA 2 NPU + Loom Qwen4).

Run over stdio (for MCP clients / Qwen-Agent / Antigravity):
  .venv/bin/python src/desktop_game_mcp.py

Environment variables:
  XDNA_ZMQ         ZMQ endpoint for XDNA 2 FlexMLRT YOLO sidecar (default tcp://127.0.0.1:5555)
  XDNA_MODEL_ONNX  Local ONNX path for ZMQ handshake (default: option_b_model from config.toml, omniparser-icon-640)
  XDNA_DRY_RUN     Set to 1 to disable actual mouse/keyboard injection (default 0)
"""
from __future__ import annotations

import base64
import functools
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from waypilot.browser_cdp import (
    browser_click as _browser_click,
    browser_fill as _browser_fill,
    browser_get_elements as _browser_get_elements,
    browser_list_tabs as _browser_list_tabs,
    browser_navigate as _browser_navigate,
    browser_read_page as _browser_read_page,
    browser_switch_tab as _browser_switch_tab,
    is_cdp_available as _is_cdp_available,
)
from waypilot.config import load_config
from waypilot.desktop_ops import focus_window as _focus_window
from waypilot.desktop_ops import launch_app as _launch_app
from waypilot.desktop_ops import list_windows as _list_windows
from waypilot.desktop_ops import open_url as _open_url
from waypilot.desktop_ops import set_level as _set_level
from waypilot.desktop_ops import wrong_window as _wrong_window
from waypilot.flm_vision_client import FlmVisionClient
from waypilot.memory_store import (
    find_recent_files as _find_recent_files,
    forget_fact as _forget_fact,
    read_clipboard as _read_clipboard,
    remember_fact as _remember_fact,
)
from waypilot.monitors import switch_monitor as _switch_monitor
from waypilot.qwen4_agent import _render_som_image, _render_zoom_image
from waypilot.reflex_engine import ThreeSpeedOperator
from waypilot.system_info import system_info as _system_info
from waypilot.workflows import (
    delete_workflow as _delete_workflow,
    list_workflows as _list_workflows,
    run_workflow as _run_workflow,
    save_workflow as _save_workflow,
)
from waypilot.xdna_vision_client import probe_loom_endpoints

mcp = MCPServer("waypilot")
_operator: ThreeSpeedOperator | None = None
_flm: FlmVisionClient | None = None


def get_flm() -> FlmVisionClient:
    global _flm
    if _flm is None:
        cfg = load_config()
        _flm = FlmVisionClient(base_url=cfg.npu.option_a_url)
    return _flm


def get_op() -> ThreeSpeedOperator:
    global _operator
    if _operator is None:
        cfg = load_config()
        model_env = os.environ.get("XDNA_MODEL_ONNX")
        model_path = Path(model_env) if model_env else (cfg.option_b_onnx if cfg.option_b_onnx.is_file() else None)
        dry_run = not cfg.control.live_execute
        _operator = ThreeSpeedOperator(
            zmq_endpoint=cfg.npu.option_b_zmq,
            model_path=model_path,
            dry_run=dry_run,
            repro_root=cfg.paths.repro_dir,
        )
    return _operator


def tool(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Register an MCP tool that tells the client why it failed (e.g. Emergency Stop).

    The MCP SDK hides the text of any exception other than ToolError.
    """

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except Exception as ex:
            raise ToolError(str(ex) or type(ex).__name__) from ex

    return mcp.tool()(wrapper)


@tool
def npu_status() -> str:
    """Return live status of the XDNA 2 NPU vision sidecar, uinput, and local Loom endpoints."""
    op = get_op()
    if op.parser.detector is not None and not op.parser.npu_detector_connected:
        op.parser.npu_detector_connected = op.parser.detector.connect()
    flm = get_flm()
    flm_online = flm.is_online()
    cfg = load_config()
    return json.dumps({
        "waypilot_option_b_zmq_connected": op.parser.npu_detector_connected,
        "waypilot_option_b_input_size": list(op.parser.detector.input_size) if op.parser.detector else None,
        "waypilot_option_a_flm_online": flm_online,
        "waypilot_option_a_flm_model": flm.active_model() if flm_online else None,
        "chrome_cdp_available": _is_cdp_available(cfg.browser.cdp_url),
        "chrome_cdp_url": cfg.browser.cdp_url,
        "uinput_writable": op.input.uinput_available,
        "dry_run": op.input.dry_run,
        "last_timings": op.last_timings,
        "configured_loom_model": cfg.llm.model,
        "loom_endpoints": probe_loom_endpoints(),
    }, indent=2)


@tool
def get_screen_state(diff_only: bool = False, include_ocr: bool = True, active_window: bool = False) -> str:
    """Capture desktop/game screen and return compact numbered Set-of-Marks elements (or incremental diff)."""
    op = get_op()
    obs = op.observe(active_window=active_window, diff_only=diff_only, include_ocr=include_ocr)
    return (
        f"screen={obs['screen_size']} npu={obs['npu_connected']} timings={obs['timings']}\n"
        f"{obs['text']}"
    )


@tool
def see_screen(
    region: Literal["full", "taskbar", "top", "left_sidebar"] = "full",
    include_ocr: bool = True,
) -> list[str | Image]:
    """Look at the screen: returns an annotated image plus a text list of the numbered boxes.

    Cyan boxes are NPU-detected icons, green boxes are OCR text, red dots are exact click centers, and the
    top X / left Y rulers are in full-screen pixels. Pass a box ID to click_element(), or read coordinates
    off the rulers for click_xy(). Use region='top' for search/address bars, 'taskbar' for bottom panel
    icons (never runs OCR), 'left_sidebar' for sidebars, or 'full' for the whole screen.
    """
    op = get_op()
    op.ensure_npu_connected()
    summary, b64 = _render_som_image(op, region, include_ocr=include_ocr)
    return [summary, Image(data=base64.b64decode(b64), format="jpeg")]


@tool
def zoom_region(x: int, y: int, size: int = 640) -> list[str | Image]:
    """Zoom into a size x size square centered at (x, y) for tiny buttons, links, or checkboxes.

    Returns a sharp annotated image plus a text list of the numbered boxes. Box IDs and the X/Y rulers map
    to full-screen coordinates, so they work directly with click_element() and click_xy(). size is clamped
    to 240-1280.
    """
    op = get_op()
    op.ensure_npu_connected()
    summary, b64 = _render_zoom_image(op, x, y, size)
    return [summary, Image(data=base64.b64decode(b64), format="jpeg")]


@tool
def click_element(element_id: int, button: str = "left", double: bool = False) -> str:
    """Click the center of an element ID from the latest see_screen(), zoom_region() or get_screen_state()."""
    return json.dumps(get_op().click_element(element_id, button=button, double=double))


@tool
def click_xy(x: int, y: int, button: str = "left", double: bool = False) -> str:
    """Click absolute screen coordinates (x, y)."""
    rec = get_op().input.click_abs(x, y, button=button, double=double)
    return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run})


@tool
def hold_key(key: str, hold_ms: int = 80) -> str:
    """Press and hold a key or combo (e.g. 'w', 'space', 'ctrl+s') for hold_ms milliseconds."""
    rec = get_op().input.hold_key(key, hold_ms=hold_ms)
    return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run})


@tool
def move_mouse_rel(dx: int, dy: int, steps: int = 4) -> str:
    """Relative mouse movement for 3D game camera look."""
    rec = get_op().input.move_rel(dx, dy, steps=steps)
    return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run})


@tool
def list_windows() -> str:
    """List currently open KDE Plasma 6 desktop windows (title, app class, active, minimized)."""
    return json.dumps(_list_windows(), indent=2)


@tool
def launch_app(query: str) -> str:
    """Launch a Linux desktop app directly by name (e.g. 'chrome', 'files', 'terminal', 'settings')."""
    return json.dumps(_launch_app(query))


@tool
def focus_window(query: str) -> str:
    """Bring an open KDE window to the foreground matching title or app class."""
    return json.dumps(_focus_window(query))


@tool
def open_url(url: str) -> str:
    """Open a web URL or file path immediately in the default handler."""
    return json.dumps(_open_url(url))


@tool
def scroll(clicks: int, x: int | None = None, y: int | None = None) -> str:
    """Scroll mouse wheel (+clicks = up, -clicks = down), optionally at (x, y)."""
    rec = get_op().input.scroll(clicks, x=x, y=y)
    return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run})


@tool
def drag(x1: int, y1: int, x2: int, y2: int, duration_ms: int = 260) -> str:
    """Smooth left-button mouse drag from (x1, y1) to (x2, y2). Returns screen_changed verification."""
    return json.dumps(get_op().drag(x1, y1, x2, y2, duration_ms=duration_ms))


def _check_window(window: str) -> None:
    if window and not get_op().input.dry_run and (why := _wrong_window(window)) is not None:
        raise ValueError(why)


@tool
def switch_monitor(monitor: str = "other") -> str:
    """Choose which monitor Waypilot sees and clicks on: a name such as 'HDMI-A-1', or 'built-in' or 'other'."""
    return json.dumps(_switch_monitor(monitor))


@tool
def system_info() -> str:
    """Read process count, CPU, memory, disk space, battery and power profile, with the busiest and largest programs."""
    return json.dumps(_system_info())


@tool
def set_level(
    setting: Literal["brightness", "volume"], percent: int | None = None, change: int | None = None, monitor: str = ""
) -> str:
    """Set screen brightness or sound volume to percent, or change it by a number of points (e.g. -10).

    Brightness applies to monitor ('built-in', 'HDMI', 'all'), or to the watched one if it is empty.
    """
    return json.dumps(_set_level(setting, percent, change, monitor))


@tool
def paste_text(text: str, window: str = "") -> str:
    """Terminal-aware instant clipboard paste (Ctrl+Shift+V in terminals, Ctrl+V in GUI apps).

    Pass window (app or title) to paste only if that window is active.
    """
    _check_window(window)
    rec = get_op().input.paste_text(text)
    return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run})


@tool
def type_text(text: str, window: str = "") -> str:
    """Type ASCII text into the focused field. Pass window (app or title) to type only if that window is active."""
    _check_window(window)
    rec = get_op().input.type_text(text)
    return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run})


@tool
def inspect_crop(element_id: int, pad: int = 16) -> str:
    """Return a tight base64 PNG crop around element_id (VLM escape hatch for ambiguous UI/glitches)."""
    return json.dumps(get_op().inspect_crop_b64(element_id, pad=pad))


@tool
def run_reflex_procedure(steps_json: str, max_iterations: int = 1) -> str:
    """Run a JSON list of steps without per-step LLM calls.

    Steps: {"op":"wait_ms","ms"}, {"op":"hold_key","key","hold_ms"}, {"op":"click_label","contains"},
    {"op":"click_xy","x","y"}, {"op":"move_rel","dx","dy"}, {"op":"type","text","window"}.
    """
    steps: list[dict[str, Any]] = json.loads(steps_json)
    return json.dumps(get_op().run_reflex_procedure(steps, max_iterations=max_iterations), indent=2)


@tool
def get_debug_history(seconds: float = 15.0) -> str:
    """Inspect recent frames, actions, and frame-delta motion scores from the rolling 45s debug ring buffer."""
    return json.dumps(get_op().ring.recent_summary(seconds=seconds), indent=2)


@tool
def analyze_screen_flm(prompt: str, element_id: int | None = None, active_window: bool = False) -> str:
    """Option A (FastFlowLM NPU VLM): Visually analyze the current screen or a cropped element on the XDNA 2 NPU."""
    op = get_op()
    flm = get_flm()
    if not flm.is_online():
        return json.dumps({
            "error": "FastFlowLM NPU server is not running. Switch NPU mode with: ./scripts/npu_mode.sh option-a"
        })
    if element_id is not None and op.last_image is not None:
        el = op.find_element(element_id)
        w, h = op.last_image.size
        x1, y1, x2, y2 = el.bbox
        img = op.last_image.crop((max(0, x1 - 24), max(0, y1 - 24), min(w, x2 + 24), min(h, y2 + 24)))
    else:
        img, _ = op.capturer.capture(active_window=active_window)
    res = flm.analyze_image(img, prompt)
    return json.dumps(res, indent=2)


@tool
def save_repro_bundle(reason: str = "bug_capture") -> str:
    """Dump the rolling 45s debug ring buffer (JPEG frames + timeline JSON) to disk for bug investigation."""
    op = get_op()
    bundle = op.ring.dump_repro_bundle(op.repro_root, reason=reason)
    return json.dumps({"bundle_path": str(bundle)})


@tool
def browser_list_tabs() -> str:
    """List open Chrome tabs via CDP (127.0.0.1:9222)."""
    return json.dumps(_browser_list_tabs(), indent=2)


@tool
def browser_switch_tab(query: str) -> str:
    """Switch to an open Chrome tab by 1-based index, title substring, or URL substring via CDP."""
    return json.dumps(_browser_switch_tab(query), indent=2)


@tool
def browser_navigate(url: str, tab_query: str | None = None, new_tab: bool = False) -> str:
    """Navigate the active or specified Chrome tab to a URL via CDP."""
    return json.dumps(_browser_navigate(url, tab_query=tab_query, new_tab=new_tab), indent=2)


@tool
def browser_get_elements(filter_text: str = "", limit: int = 60, tab_query: str | None = None) -> str:
    """Extract clickable DOM links, buttons, and inputs from Chrome via CDP."""
    return json.dumps(_browser_get_elements(filter_text=filter_text, limit=limit, tab_query=tab_query), indent=2)


@tool
def browser_click(wp_id: int, tab_query: str | None = None) -> str:
    """Click a DOM element ID returned by browser_get_elements() via CDP."""
    return json.dumps(_browser_click(wp_id, tab_query=tab_query), indent=2)


@tool
def browser_fill(wp_id: int, text: str, press_enter: bool = False, tab_query: str | None = None) -> str:
    """Fill an input/textarea DOM element ID returned by browser_get_elements() via CDP."""
    return json.dumps(_browser_fill(wp_id, text, press_enter=press_enter, tab_query=tab_query), indent=2)


@tool
def browser_read_page(max_chars: int = 4000, tab_query: str | None = None) -> str:
    """Read visible text of the active or specified Chrome tab via CDP."""
    return json.dumps(_browser_read_page(max_chars=max_chars, tab_query=tab_query), indent=2)


@tool
def read_clipboard(max_chars: int = 4000) -> str:
    """Read the current KDE / Wayland clipboard text."""
    return json.dumps(_read_clipboard(max_chars=max_chars), indent=2)


@tool
def find_recent_files(folder: str = "Downloads", pattern: str = "*", limit: int = 10) -> str:
    """List recently modified files in a friendly folder ('Downloads', 'Desktop', 'Documents', 'Projects') or path."""
    return json.dumps(_find_recent_files(folder=folder, pattern=pattern, limit=limit), indent=2)


@tool
def remember_fact(key: str, value: str) -> str:
    """Save a persistent user preference, path, or fact into ~/.config/waypilot/memory.json."""
    return json.dumps(_remember_fact(key, value), indent=2)


@tool
def forget_fact(key: str) -> str:
    """Remove a saved key from persistent personal memory."""
    return json.dumps(_forget_fact(key), indent=2)


@tool
def save_workflow(name: str, steps_json: str, description: str = "") -> str:
    """Save a named reflex workflow (JSON list of steps) to ~/.config/waypilot/workflows.json."""
    return json.dumps(_save_workflow(name, description, json.loads(steps_json)), indent=2)


@tool
def list_workflows() -> str:
    """List all saved reflex workflows/macros."""
    return json.dumps(_list_workflows(), indent=2)


@tool
def run_workflow(name: str) -> str:
    """Run a saved reflex workflow/macro by name deterministically without LLM turns."""
    op = get_op()
    return json.dumps(_run_workflow(name, op, dry_run=op.input.dry_run), indent=2)


@tool
def delete_workflow(name: str) -> str:
    """Delete a saved reflex workflow/macro by name."""
    return json.dumps(_delete_workflow(name), indent=2)


if __name__ == "__main__":
    mcp.run()
