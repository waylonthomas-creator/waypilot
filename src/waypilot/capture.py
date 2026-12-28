"""Fast KDE Wayland screen/window capture + lightweight perceptual frame diff.

Priority:
  1. Persistent PipeWire ScreenCast daemon (/dev/shm/waypilot-frame.json) -> ~1-3 ms!
  2. Fallback to KDE `spectacle -b -n` (~215 ms) or `grim` when daemon is stopped.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np
from PIL import Image

from waypilot.screen_layout import Frame, frame_from_meta

SHM_META = Path("/dev/shm/waypilot-frame.json")


def compute_frame_delta(prev_img: Image.Image | None, curr_img: Image.Image) -> float:
    """Return normalized mean absolute pixel diff [0.0..1.0] in <1 ms."""
    if prev_img is None:
        return 1.0
    # Shrink before converting: converting a whole 4K frame first is far slower.
    a, b = (
        np.asarray(img.resize((64, 36), Image.Resampling.BILINEAR, reducing_gap=2.0).convert("L"), dtype=np.float32)
        for img in (prev_img, curr_img)
    )
    return float(np.mean(np.abs(a - b)) / 255.0)


class ScreenCapturer:
    """Captures desktop or active window frames on KDE Plasma Wayland."""

    def __init__(self, max_shm_age_s: float = 2.0) -> None:
        self.max_shm_age_s = max_shm_age_s
        self.last_source = "none"
        self.last_frame: Frame | None = None  # what the last captured image shows, for mapping clicks
        self._tmp_dir = Path(tempfile.mkdtemp(prefix="xdna-cap-"))
        self._has_spectacle = shutil.which("spectacle") is not None
        self._has_grim = shutil.which("grim") is not None

    @staticmethod
    def frame_stamp() -> float | None:
        """When the published frame last changed, without loading its pixels."""
        try:
            return float(json.loads(SHM_META.read_text(encoding="utf-8"))["frame_ts"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _try_pipewire_shm(self) -> tuple[Image.Image, float] | None:
        if not SHM_META.is_file():
            return None
        t0 = time.perf_counter()
        try:
            meta = json.loads(SHM_META.read_text(encoding="utf-8"))
            if time.time() - float(meta.get("ts", 0.0)) > self.max_shm_age_s:
                return None
            raw_path = Path(meta["raw_path"])
            w, h = int(meta["width"]), int(meta["height"])
            raw = raw_path.read_bytes()
            stride = int(meta.get("stride", w * 3))
            expected = stride * h
            if len(raw) < expected:
                return None
            img = Image.frombytes("RGB", (w, h), raw[:expected], "raw", "RGB", stride)
            self.last_source = "pipewire_shm"
            self.last_frame = frame_from_meta(meta)
            return img, round((time.perf_counter() - t0) * 1000.0, 2)
        except Exception:
            return None

    def capture(self, active_window: bool = False) -> tuple[Image.Image, float]:
        """Capture a frame and return (PIL.Image RGB, capture_ms)."""
        if not active_window:
            pw = self._try_pipewire_shm()
            if pw is not None:
                return pw

        t0 = time.perf_counter()
        out_file = self._tmp_dir / "frame.png"
        if out_file.exists():
            out_file.unlink()

        if self._has_spectacle:
            mode_flag = "-a" if active_window else "-f"
            cmd = ["spectacle", mode_flag, "-b", "-n", "-o", str(out_file)]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=5.0)
            if proc.returncode != 0 or not out_file.is_file():
                raise RuntimeError(f"spectacle capture failed: {proc.stderr.strip()}")
            self.last_source = "spectacle"
        elif self._has_grim:
            proc = subprocess.run(["grim", str(out_file)], capture_output=True, text=True, timeout=5.0)
            if proc.returncode != 0 or not out_file.is_file():
                raise RuntimeError(f"grim capture failed: {proc.stderr.strip()}")
            self.last_source = "grim"
        else:
            raise RuntimeError("No Wayland screenshot backend found (need PipeWire daemon, spectacle, or grim)")

        with Image.open(out_file) as im:
            rgb = im.convert("RGB")
        # Without the capture daemon, a full screenshot spans every monitor.
        self.last_frame = Frame(*rgb.size, kind="window" if active_window else "workspace")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return rgb, round(elapsed_ms, 2)

    def close(self) -> None:
        shutil.rmtree(self._tmp_dir, ignore_errors=True)
