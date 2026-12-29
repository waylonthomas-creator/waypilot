"""Keeps what was read on the screen, so that the next look only has to read what changed.

Reading a whole screen takes about a second, and most of it is the same as a moment ago. The map starts to
look when the user presses the talk key, so that it is ready when they finish the sentence. It does nothing
while Waypilot is idle.

Only the text and icons are kept, never a position that was chosen earlier: every request still takes its own
picture, and a kept result is used only where that picture is the same, pixel for pixel.
"""
from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any

import numpy as np
from PIL import Image

Box = tuple[int, int, int, int]
JOIN_ROWS = 48  # changes closer together than this are read as one area
MARGIN = 24
EDGE = 12, 4  # around a line of text: read again and again without it, a line loses its first letters
MIN_SIDE = 200  # the text finder does badly on thin strips
MAX_SHARE = 0.5  # above this, reading everything is as fast
POLL_S = 0.25


def changed_areas(before: np.ndarray, now: np.ndarray) -> list[Box]:
    """The parts of the picture that differ, as boxes."""
    height, width = now.shape[:2]
    diff = before.reshape(height, -1) != now.reshape(height, -1)
    rows = np.flatnonzero(diff.any(axis=1))
    if not len(rows):
        return []
    breaks = np.flatnonzero(np.diff(rows) > JOIN_ROWS)
    out = []
    for first, last in zip(rows[np.concatenate(([0], breaks + 1))], rows[np.concatenate((breaks, [len(rows) - 1]))], strict=True):
        cols = np.flatnonzero(diff[first:last + 1].any(axis=0)) // 3
        out.append((int(cols[0]), int(first), int(cols[-1]) + 1, int(last) + 1))
    return out


def _touches(a: Box, b: Box) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _around(a: Box, b: Box) -> Box:
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


def _padded(box: Box) -> Box:
    return box[0] - EDGE[0], box[1] - EDGE[1], box[2] + EDGE[0], box[3] + EDGE[1]


def areas_to_read(changes: list[Box], texts: list[Box], width: int, height: int) -> list[Box]:
    """The changed areas, widened so that no line of text is cut in two."""
    areas = []
    for x1, y1, x2, y2 in changes:
        dx, dy = max(MARGIN, (MIN_SIDE - x2 + x1) // 2), max(MARGIN, (MIN_SIDE - y2 + y1) // 2)
        areas.append((x1 - dx, y1 - dy, x2 + dx, y2 + dy))
    grown = True
    while grown:
        grown = False
        for i, area in enumerate(areas):
            for box in [_padded(t) for t in texts if _touches(area, t)] + [a for a in areas[i + 1:] if _touches(area, a)]:
                area = _around(area, box)
            if area != areas[i]:
                areas[i], grown = area, True
        areas = [a for i, a in enumerate(areas) if not any(_around(a, b) == b for b in areas[:i])]
        areas = [a for i, a in enumerate(areas) if not any(a != b and _around(a, b) == b for b in areas)]
    return [(max(0, a[0]), max(0, a[1]), min(width, a[2]), min(height, a[3])) for a in areas]


class ScreenMap:
    """read_text(image, box) and read_icons(image) do the actual reading."""

    def __init__(self, read_text: Callable[[Image.Image, Box], tuple[list[Any], float]],
                 read_icons: Callable[[Image.Image], tuple[list[Any], float]],
                 capture: Callable[[], Image.Image | None], stamp: Callable[[], float | None]) -> None:
        self._read_text, self._read_icons = read_text, read_icons
        self._capture, self._stamp = capture, stamp
        self._lock = threading.Lock()  # one reading at a time; a request waits for the one under way and then uses it
        self._pixels: np.ndarray | None = None
        self._texts: list[Any] = []
        self._icons: list[Any] = []
        self._watch_until = 0.0
        self._watcher: threading.Thread | None = None
        self.last_how = ""  # same, part or full, for the log

    def read(self, image: Image.Image) -> tuple[list[Any], list[Any], dict[str, float]]:
        """(icons, texts, times) for this picture. The elements are copies that the caller may change."""
        pixels = np.asarray(image.convert("RGB"))
        with self._lock:
            times = self._update(image, pixels)
            return [replace(e) for e in self._icons], [replace(e) for e in self._texts], times

    def _update(self, image: Image.Image, pixels: np.ndarray) -> dict[str, float]:
        height, width = pixels.shape[:2]
        known = self._pixels is not None and self._pixels.shape == pixels.shape
        changes = changed_areas(self._pixels, pixels) if known and self._pixels is not None else [(0, 0, width, height)]
        times = {"npu_ms": 0.0, "ocr_ms": 0.0}
        if not changes:
            self.last_how = "same"
            return times
        areas = areas_to_read(changes, [t.bbox for t in self._texts], width, height) if known else changes
        if sum((a[2] - a[0]) * (a[3] - a[1]) for a in areas) > MAX_SHARE * width * height:
            areas = [(0, 0, width, height)]
        whole = areas == [(0, 0, width, height)]
        kept = [] if whole else [t for t in self._texts if not any(_touches(a, t.bbox) for a in areas)]
        self._pixels = None  # if reading fails, nothing old may be used
        with ThreadPoolExecutor(max_workers=1) as pool:
            reading = pool.submit(self._read_icons, image)
            for area in areas:
                texts, ms = self._read_text(image, area)
                kept += texts
                times["ocr_ms"] += ms
            icons, times["npu_ms"] = reading.result()
        self._icons, self._texts, self._pixels = icons, kept, pixels
        self.last_how = "full" if whole else "part"
        return times

    def texts(self) -> list[Any] | None:
        """What can be read on the screen now, or None if there is no picture of it."""
        image = self._capture()
        return None if image is None else self.read(image)[1]

    def stamp(self) -> float | None:
        """When the screen last changed."""
        return self._stamp()

    def forget(self) -> None:
        with self._lock:
            self._pixels = None

    def watch(self, seconds: float) -> None:
        """Keep the map up to date for this long, unless stop() comes first."""
        self._watch_until = time.monotonic() + seconds
        if self._watcher is None or not self._watcher.is_alive():
            self._watcher = threading.Thread(target=self._follow, daemon=True)
            self._watcher.start()

    def stop(self) -> None:
        self._watch_until = 0.0

    def _follow(self) -> None:
        seen: float | None = None
        while time.monotonic() < self._watch_until:
            stamp = self._stamp()
            if stamp is not None and stamp != seen:
                seen = stamp
                try:
                    if (image := self._capture()) is not None:
                        self.read(image)
                except Exception as ex:  # looking ahead is only a head start
                    print(f"[map] could not look ahead: {ex}", flush=True)
                    return
            time.sleep(POLL_S)
