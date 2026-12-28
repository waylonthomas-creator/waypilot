"""Where each monitor sits on the KDE desktop, and which part of it a captured frame shows.

KWin maps an absolute uinput pointer onto the whole workspace (the bounding box of every
monitor, in logical pixels), while a captured frame shows one monitor in physical pixels.
This module converts between the two. Standard library only, because the overlay, command
bar and capture daemon run under the system Python.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FRAME_META = Path("/dev/shm/waypilot-frame.json")
_CACHE_S = 3.0
_cache: tuple[float, list["Output"]] | None = None

Rect = tuple[float, float, float, float]  # x, y, width, height in logical desktop pixels


@dataclass(frozen=True)
class Output:
    name: str
    x: int
    y: int
    w: int
    h: int
    scale: float

    @property
    def rect(self) -> Rect:
        return (self.x, self.y, self.w, self.h)

    def matches_pixels(self, w: int, h: int) -> bool:
        """True if a frame of w x h physical pixels fits this monitor (logical sizes are rounded)."""
        return abs(self.w * self.scale - w) <= 3 and abs(self.h * self.scale - h) <= 3


@dataclass(frozen=True)
class Frame:
    """Size in pixels and origin of a captured image: 'stream', 'workspace' or 'window'."""

    width: int
    height: int
    kind: str = "stream"
    position: tuple[int, int] | None = None
    monitor: str | None = None


class LayoutError(RuntimeError):
    """The place on the desktop that a frame coordinate refers to is not known."""


def _parse_outputs(text: str) -> list[Output]:
    """Parse `KWin supportInformation` or `kscreen-doctor -o`."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    if "\nScreens\n" in text:
        text = text.split("\nScreens\n", 1)[1].split("\nCompositing\n", 1)[0]
    outputs = []
    for block in re.split(r"(?m)^(?=Screen \d+:|Output: )", text):
        name = re.search(r"(?m)^\s*Name: (\S+)|^Output: \d+ (\S+)", block)
        geo = re.search(r"Geometry: (-?\d+),(-?\d+)[, ](\d+)x(\d+)", block)
        if not name or not geo or re.search(r"(?m)^\s*(Enabled: (0|false)|disabled)\s*$", block):
            continue
        scale = re.search(r"Scale: ([\d.]+)", block)
        x, y, w, h = map(int, geo.groups())
        outputs.append(Output(name.group(1) or name.group(2), x, y, w, h, float(scale.group(1)) if scale else 1.0))
    return outputs


def get_outputs(max_age_s: float = _CACHE_S) -> list[Output]:
    """Enabled monitors, or [] when KDE cannot be asked."""
    global _cache
    now = time.monotonic()
    if _cache is not None and now - _cache[0] < max_age_s:
        return _cache[1]
    outputs: list[Output] = []
    for cmd in (
        ["qdbus6", "org.kde.KWin", "/KWin", "org.kde.KWin.supportInformation"],
        ["kscreen-doctor", "-o"],
    ):
        if not shutil.which(cmd[0]):
            continue
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode == 0:
            outputs = _parse_outputs(proc.stdout)
        if outputs:
            break
    _cache = (now, outputs)
    return outputs


def workspace_rect(outputs: list[Output]) -> Rect:
    x = min(o.x for o in outputs)
    y = min(o.y for o in outputs)
    return (x, y, max(o.x + o.w for o in outputs) - x, max(o.y + o.h for o in outputs) - y)


def read_stream_frame() -> Frame | None:
    """Describe the frame that the capture daemon last published."""
    try:
        meta: dict[str, Any] = json.loads(FRAME_META.read_text(encoding="utf-8"))
        return frame_from_meta(meta)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def frame_from_meta(meta: dict[str, Any]) -> Frame:
    pos = meta.get("position")
    return Frame(
        int(meta["width"]),
        int(meta["height"]),
        "window" if meta.get("source_type") == 2 else "stream",
        (int(pos[0]), int(pos[1])) if pos else None,
        meta.get("monitor"),
    )


def find_output(frame: Frame, outputs: list[Output]) -> Output | None:
    """The monitor a frame shows, or None if that is ambiguous."""
    if frame.kind != "stream":
        return None
    named = [o for o in outputs if o.name == frame.monitor]
    if named:
        return named[0]
    if frame.position is not None:
        at_pos = [o for o in outputs if (o.x, o.y) == frame.position]
        if len(at_pos) == 1:
            return at_pos[0]
    same_size = [o for o in outputs if o.matches_pixels(frame.width, frame.height)]
    if len(same_size) == 1:
        return same_size[0]
    return outputs[0] if len(outputs) == 1 else None


def pick_gdk_monitor(display: Any) -> Any | None:
    """The GDK monitor that Waypilot is watching, or None to let KDE choose."""
    frame = read_stream_frame()
    out = find_output(frame, get_outputs(max_age_s=30.0)) if frame else None
    if out is None:
        return None
    monitors = display.get_monitors()
    for i in range(monitors.get_n_items()):
        if monitors.get_item(i).get_connector() == out.name:
            return monitors.get_item(i)
    return None


def frame_to_workspace(x: float, y: float, frame: Frame, outputs: list[Output]) -> tuple[float, float]:
    """Convert a frame pixel to a 0..1 position on the whole workspace.

    Raises LayoutError instead of guessing, because a wrong guess clicks on something else.
    """
    if not (0 <= x <= frame.width and 0 <= y <= frame.height):
        raise LayoutError(f"({x}, {y}) is outside the {frame.width}x{frame.height} screen image")
    if frame.kind == "window":
        raise LayoutError("The last capture shows a single window, so its position on the desktop is unknown. Look at the full screen first.")
    fx, fy = x / frame.width, y / frame.height
    if frame.kind == "workspace" or not outputs:
        return fx, fy
    out = find_output(frame, outputs)
    if out is None:
        names = ", ".join(o.name for o in outputs)
        raise LayoutError(f"Cannot tell which monitor ({names}) the {frame.width}x{frame.height} capture shows, so clicking is blocked")
    wx, wy, ww, wh = workspace_rect(outputs)
    return (out.x + fx * out.w - wx) / ww, (out.y + fy * out.h - wy) / wh
