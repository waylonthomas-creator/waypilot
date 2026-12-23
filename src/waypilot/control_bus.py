"""Shared low-latency IPC bus in /dev/shm for Emergency Stop & Skydive HUD overlay."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

SHM_DIR = Path("/dev/shm")
CONTROL_PATH = SHM_DIR / "waypilot-control.json"
OVERLAY_PATH = SHM_DIR / "waypilot-overlay.json"


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(tmp, path)


def read_control() -> dict[str, Any]:
    if not CONTROL_PATH.is_file():
        return {"emergency_stop": False, "reason": "", "ts": 0.0}
    try:
        return json.loads(CONTROL_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"emergency_stop": False, "reason": "", "ts": 0.0}


def is_emergency_stopped() -> bool:
    return bool(read_control().get("emergency_stop", False))


def set_emergency_stop(stopped: bool, reason: str = "") -> dict[str, Any]:
    state = {"emergency_stop": bool(stopped), "reason": reason, "ts": time.time()}
    _atomic_write(CONTROL_PATH, state)
    publish_toast(
        f"EMERGENCY STOP ACTIVE ({reason or 'hotkey'}) — Press ⌃⌥R (Ctrl+Win+R) to resume"
        if stopped
        else "Waypilot RESUMED (ARMED)",
        level="danger" if stopped else "ok",
        duration_s=4.0,
    )
    return state


def read_overlay() -> dict[str, Any]:
    if not OVERLAY_PATH.is_file():
        return {}
    try:
        return json.loads(OVERLAY_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def publish_click_target(x: int, y: int, label: str = "", duration_s: float = 0.75) -> None:
    cur = read_overlay()
    cur["reticle"] = {
        "x": int(x),
        "y": int(y),
        "label": label[:48],
        "expires_at": time.time() + duration_s,
    }
    _atomic_write(OVERLAY_PATH, cur)


def publish_toast(message: str, level: str = "info", duration_s: float = 3.0) -> None:
    cur = read_overlay()
    cur["toast"] = {
        "message": message[:320],
        "level": level,
        "expires_at": time.time() + duration_s,
    }
    _atomic_write(OVERLAY_PATH, cur)


def publish_npu_badge(badge: str) -> None:
    cur = read_overlay()
    cur["npu_badge"] = badge[:48]
    cur["badge_ts"] = time.time()
    _atomic_write(OVERLAY_PATH, cur)
