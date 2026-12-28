"""Unified Linux Wayland + Game input controller via native evdev /dev/uinput.

Supports:
  - Absolute mouse clicks (desktop UI & menus)
  - Relative mouse deltas (3D game camera look)
  - Press-and-hold keyboard keys (WASD movement, combos)
  - Text typing
  - Safe dry-run mode and emergency stop flag
"""
from __future__ import annotations

import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import evdev
from evdev import AbsInfo, UInput, ecodes as e

from waypilot.config import live_execution_allowed
from waypilot.control_bus import is_emergency_stopped, publish_click_target
from waypilot.desktop_ops import qdbus
from waypilot.screen_layout import Frame, frame_to_workspace, get_outputs, read_stream_frame

# Range of the absolute pointer. KWin stretches it over the whole workspace, whatever its size.
ABS_RANGE = 65535

KEY_MAP: dict[str, int] = {
    "enter": e.KEY_ENTER,
    "return": e.KEY_ENTER,
    "esc": e.KEY_ESC,
    "escape": e.KEY_ESC,
    "tab": e.KEY_TAB,
    "space": e.KEY_SPACE,
    "backspace": e.KEY_BACKSPACE,
    "up": e.KEY_UP,
    "down": e.KEY_DOWN,
    "left": e.KEY_LEFT,
    "right": e.KEY_RIGHT,
    "ctrl": e.KEY_LEFTCTRL,
    "alt": e.KEY_LEFTALT,
    "shift": e.KEY_LEFTSHIFT,
    "super": e.KEY_LEFTMETA,
    "meta": e.KEY_LEFTMETA,
    "win": e.KEY_LEFTMETA,
    "control": e.KEY_LEFTCTRL,
    "delete": e.KEY_DELETE,
    "del": e.KEY_DELETE,
    "insert": e.KEY_INSERT,
    "home": e.KEY_HOME,
    "end": e.KEY_END,
    "pageup": e.KEY_PAGEUP,
    "page_up": e.KEY_PAGEUP,
    "pagedown": e.KEY_PAGEDOWN,
    "page_down": e.KEY_PAGEDOWN,
    "printscreen": e.KEY_SYSRQ,
    "minus": e.KEY_MINUS,
    "equal": e.KEY_EQUAL,
    "-": e.KEY_MINUS,
    "=": e.KEY_EQUAL,
    ",": e.KEY_COMMA,
    ".": e.KEY_DOT,
    "/": e.KEY_SLASH,
}
for ch in "abcdefghijklmnopqrstuvwxyz":
    KEY_MAP[ch] = getattr(e, f"KEY_{ch.upper()}")
for d in "0123456789":
    KEY_MAP[d] = getattr(e, f"KEY_{d}")
for n in range(1, 13):
    KEY_MAP[f"f{n}"] = getattr(e, f"KEY_F{n}")

SHIFT_CHARS: dict[str, str] = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5",
    "^": "6", "&": "7", "*": "8", "(": "9", ")": "0",
    "_": "minus", "+": "equal", ":": "semicolon", '"': "apostrophe",
    "?": "slash", "<": "comma", ">": "dot", "~": "grave",
    "{": "leftbrace", "}": "rightbrace", "|": "backslash",
}
PUNCT_MAP: dict[str, int] = {
    "-": e.KEY_MINUS, "=": e.KEY_EQUAL, ".": e.KEY_DOT, ",": e.KEY_COMMA,
    "/": e.KEY_SLASH, ";": e.KEY_SEMICOLON, "'": e.KEY_APOSTROPHE,
    "[": e.KEY_LEFTBRACE, "]": e.KEY_RIGHTBRACE, "\\": e.KEY_BACKSLASH, "`": e.KEY_GRAVE,
    " ": e.KEY_SPACE, "\n": e.KEY_ENTER, "\t": e.KEY_TAB,
}


@dataclass
class InputActionRecord:
    ts: float
    action: str
    params: dict[str, Any]
    dry_run: bool


class InputController:
    """Native Linux /dev/uinput controller for desktop + game automation."""

    def __init__(self, dry_run: bool = False) -> None:
        self.frame: Frame | None = None  # what the coordinates given to click_abs() and others refer to
        self.dry_run_requested = dry_run
        self.emergency_stopped = False
        self._abs_ui: UInput | None = None
        self._rel_ui: UInput | None = None
        self._kbd_ui: UInput | None = None

    @property
    def dry_run(self) -> bool:
        """True when the caller asked for dry-run or the config forbids live actions."""
        return self.dry_run_requested or not live_execution_allowed()

    @dry_run.setter
    def dry_run(self, value: bool) -> None:
        self.dry_run_requested = bool(value)

    @property
    def uinput_available(self) -> bool:
        return os.access("/dev/uinput", os.W_OK)

    def _ensure_devices(self) -> None:
        if self.dry_run or self._kbd_ui is not None:
            return
        if not self.uinput_available:
            raise PermissionError("/dev/uinput is not writable (ensure user is in 'input' group)")

        self._abs_ui = UInput(
            {
                e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
                e.EV_ABS: [
                    (e.ABS_X, AbsInfo(value=0, min=0, max=ABS_RANGE, fuzz=0, flat=0, resolution=0)),
                    (e.ABS_Y, AbsInfo(value=0, min=0, max=ABS_RANGE, fuzz=0, flat=0, resolution=0)),
                ],
            },
            name="waypilot-pointer",
            input_props=[e.INPUT_PROP_DIRECT],
        )
        self._rel_ui = UInput(
            {
                e.EV_KEY: [e.BTN_LEFT, e.BTN_RIGHT, e.BTN_MIDDLE],
                e.EV_REL: [e.REL_X, e.REL_Y, e.REL_WHEEL],
            },
            name="waypilot-gamemouse",
        )
        all_keys = list(set(list(KEY_MAP.values()) + list(PUNCT_MAP.values())))
        self._kbd_ui = UInput({e.EV_KEY: all_keys}, name="waypilot-keyboard")
        self._wait_for_kwin([self._abs_ui, self._rel_ui, self._kbd_ui])

    def _wait_for_kwin(self, devices: list[UInput], timeout_s: float = 2.0) -> None:
        """KWin ignores events from a new device until it has opened it, which would lose the first action."""
        if any(ui.device is None for ui in devices):
            self._sleep(0.5)  # evdev did not find its own device node
            return
        names = {Path(ui.device.path).name for ui in devices}
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            listed = qdbus(
                "org.kde.KWin", "/org/kde/KWin/InputDevice", "org.kde.KWin.InputDeviceManager.devicesSysNames"
            )
            if listed is None:
                self._sleep(0.5)  # KWin cannot tell us, so allow a generous fixed time
                return
            if names <= set(listed.split()):
                self._sleep(0.05)
                return
            self._sleep(0.05)
        print("[input] KWin has not listed Waypilot's input devices; the first action may be lost", file=sys.stderr)

    def _guard(self) -> None:
        if not self.dry_run and (self.emergency_stopped or is_emergency_stopped()):
            raise RuntimeError("Emergency stop is active (press ⌃⌥U or clear /dev/shm/waypilot-control.json to resume)")

    def _abs_point(self, x: int, y: int) -> tuple[int, int]:
        """Convert a pixel of the captured screen to absolute pointer units.

        Raises LayoutError when the point is off the screen or its monitor is unknown.
        """
        frame = self.frame or read_stream_frame()
        if frame is None:
            raise RuntimeError("No screen capture is available, so the click position is unknown. Look at the screen first.")
        fx, fy = frame_to_workspace(int(x), int(y), frame, get_outputs())
        return min(ABS_RANGE, round(fx * (ABS_RANGE + 1))), min(ABS_RANGE, round(fy * (ABS_RANGE + 1)))

    def _move_abs(self, point: tuple[int, int]) -> None:
        assert self._abs_ui is not None
        self._abs_ui.write(e.EV_ABS, e.ABS_X, point[0])
        self._abs_ui.write(e.EV_ABS, e.ABS_Y, point[1])
        self._abs_ui.syn()

    def _sleep(self, seconds: float) -> None:
        """Sleep in short slices so that Emergency Stop interrupts an action already under way."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            time.sleep(min(left, 0.02))
            self._guard()

    def _release(self, ui: UInput, codes: list[int]) -> None:
        """Let go of keys or buttons. Never blocked, so that a stop cannot leave them held down."""
        for code in reversed(codes):
            ui.write(e.EV_KEY, code, 0)
        ui.syn()

    def click_abs(self, x: int, y: int, button: str = "left", double: bool = False, label: str = "") -> InputActionRecord:
        self._guard()
        rec = InputActionRecord(time.time(), "click_abs", {"x": x, "y": y, "button": button, "double": double}, self.dry_run)
        if self.dry_run:
            publish_click_target(int(x), int(y), label=label or f"{button} click", dry_run=True)
            return rec
        point = self._abs_point(x, y)
        publish_click_target(int(x), int(y), label=label or f"{button} click")
        self._ensure_devices()
        assert self._abs_ui is not None
        btn = {"left": e.BTN_LEFT, "right": e.BTN_RIGHT, "middle": e.BTN_MIDDLE}.get(button, e.BTN_LEFT)
        self._move_abs(point)
        self._sleep(0.05)  # let the pointer arrive before the click
        for _ in range(2 if double else 1):
            self._guard()
            self._abs_ui.write(e.EV_KEY, btn, 1)
            self._abs_ui.syn()
            time.sleep(0.025)
            self._release(self._abs_ui, [btn])
            if double:
                time.sleep(0.04)
        return rec

    def move_rel(self, dx: int, dy: int, steps: int = 1) -> InputActionRecord:
        """Relative mouse movement for 3D game cameras."""
        self._guard()
        rec = InputActionRecord(time.time(), "move_rel", {"dx": dx, "dy": dy, "steps": steps}, self.dry_run)
        if self.dry_run:
            return rec
        self._ensure_devices()
        assert self._rel_ui is not None
        steps = max(1, int(steps))
        step_x = int(dx) // steps
        step_y = int(dy) // steps
        rem_x = int(dx) - step_x * steps
        rem_y = int(dy) - step_y * steps
        for i in range(steps):
            self._guard()
            mx = step_x + (rem_x if i == steps - 1 else 0)
            my = step_y + (rem_y if i == steps - 1 else 0)
            if mx:
                self._rel_ui.write(e.EV_REL, e.REL_X, mx)
            if my:
                self._rel_ui.write(e.EV_REL, e.REL_Y, my)
            self._rel_ui.syn()
            if steps > 1:
                time.sleep(0.008)
        return rec

    def scroll(self, clicks: int, x: int | None = None, y: int | None = None) -> InputActionRecord:
        """Scroll mouse wheel (+clicks = scroll up, -clicks = scroll down)."""
        self._guard()
        rec = InputActionRecord(time.time(), "scroll", {"clicks": clicks, "x": x, "y": y}, self.dry_run)
        if self.dry_run:
            return rec
        point = self._abs_point(x, y) if x is not None and y is not None else None
        self._ensure_devices()
        if point is not None:
            self._move_abs(point)
            time.sleep(0.02)
        assert self._rel_ui is not None
        step = 1 if clicks > 0 else -1
        for _ in range(abs(int(clicks))):
            self._guard()
            self._rel_ui.write(e.EV_REL, e.REL_WHEEL, step)
            self._rel_ui.syn()
            time.sleep(0.02)
        return rec

    def drag_abs(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 260, button: str = "left") -> InputActionRecord:
        """Smooth absolute pointer drag from (x1, y1) to (x2, y2)."""
        self._guard()
        rec = InputActionRecord(
            time.time(), "drag_abs",
            {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "duration_ms": duration_ms, "button": button},
            self.dry_run,
        )
        if self.dry_run:
            publish_click_target(int(x1), int(y1), label=f"drag -> ({x2},{y2})", dry_run=True)
            return rec
        start, end = self._abs_point(x1, y1), self._abs_point(x2, y2)
        publish_click_target(int(x1), int(y1), label=f"drag -> ({x2},{y2})")
        self._ensure_devices()
        assert self._abs_ui is not None
        btn = {"left": e.BTN_LEFT, "right": e.BTN_RIGHT, "middle": e.BTN_MIDDLE}.get(button, e.BTN_LEFT)
        self._move_abs(start)
        self._sleep(0.03)
        self._abs_ui.write(e.EV_KEY, btn, 1)
        self._abs_ui.syn()
        try:
            steps = max(4, int(duration_ms // 15))
            for i in range(1, steps + 1):
                t = i / steps
                self._move_abs((round(start[0] + (end[0] - start[0]) * t), round(start[1] + (end[1] - start[1]) * t)))
                self._sleep(max(0.008, duration_ms / 1000.0 / steps))
        finally:
            self._release(self._abs_ui, [btn])
        return rec

    def paste_text(self, text: str) -> InputActionRecord:
        """Instant terminal-aware clipboard paste via KDE Klipper (Ctrl+Shift+V in terminals, Ctrl+V in GUI)."""
        from waypilot.desktop_ops import is_terminal_active, set_clipboard

        self._guard()
        in_term = is_terminal_active()
        combo = "ctrl+shift+v" if in_term else "ctrl+v"
        rec = InputActionRecord(
            time.time(), "paste_text",
            {"chars": len(text), "combo": combo, "terminal": in_term},
            self.dry_run,
        )
        if self.dry_run:
            return rec
        res = set_clipboard(text)
        if not res.get("ok"):
            return self.type_text(text)
        time.sleep(0.03)
        self.hold_key(combo, hold_ms=45)
        return rec

    def hold_key(self, key_name: str, hold_ms: int = 60) -> InputActionRecord:
        """Press and hold a single key or '+' combo (e.g. 'ctrl+s', 'w')."""
        self._guard()
        rec = InputActionRecord(time.time(), "hold_key", {"key": key_name, "hold_ms": hold_ms}, self.dry_run)
        parts = [p.strip().lower() for p in key_name.split("+") if p.strip()]
        codes = []
        for p in parts:
            if p not in KEY_MAP:
                raise ValueError(f"Unknown key name: {p!r}")
            codes.append(KEY_MAP[p])
        if self.dry_run:
            return rec
        self._ensure_devices()
        assert self._kbd_ui is not None
        for code in codes:
            self._kbd_ui.write(e.EV_KEY, code, 1)
        self._kbd_ui.syn()
        try:
            self._sleep(max(0.01, hold_ms / 1000.0))
        finally:
            self._release(self._kbd_ui, codes)
        return rec

    def type_text(self, text: str, delay_ms: int = 12) -> InputActionRecord:
        self._guard()
        rec = InputActionRecord(time.time(), "type_text", {"text": text}, self.dry_run)
        if self.dry_run:
            return rec
        self._ensure_devices()
        assert self._kbd_ui is not None
        skipped: list[str] = []
        for ch in text:
            self._guard()
            shift = False
            if ch.isupper():
                shift = True
                code = KEY_MAP.get(ch.lower())
            elif ch in SHIFT_CHARS:
                shift = True
                mapped = SHIFT_CHARS[ch]
                code = KEY_MAP.get(mapped) or getattr(e, f"KEY_{mapped.upper()}", None)
            else:
                code = KEY_MAP.get(ch) or PUNCT_MAP.get(ch)
            if code is None:
                skipped.append(ch)
                continue
            if shift:
                self._kbd_ui.write(e.EV_KEY, e.KEY_LEFTSHIFT, 1)
            self._kbd_ui.write(e.EV_KEY, code, 1)
            self._kbd_ui.syn()
            time.sleep(delay_ms / 1000.0)
            self._kbd_ui.write(e.EV_KEY, code, 0)
            if shift:
                self._kbd_ui.write(e.EV_KEY, e.KEY_LEFTSHIFT, 0)
            self._kbd_ui.syn()
            time.sleep(delay_ms / 1000.0)
        if skipped:
            rec.params["not_typed"] = "".join(skipped)[:80]  # tell the caller; paste_text can send these
        return rec

    def close(self) -> None:
        for ui in (self._abs_ui, self._rel_ui, self._kbd_ui):
            if ui is not None:
                try:
                    ui.close()
                except Exception:
                    pass
        self._abs_ui = self._rel_ui = self._kbd_ui = None
