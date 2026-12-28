"""Shared low-latency IPC bus in /dev/shm for Emergency Stop & Skydive HUD overlay."""
from __future__ import annotations

import fcntl
import json
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from waypilot.private_files import private_stream, private_text

SHM_DIR = Path("/dev/shm")
CONTROL_PATH = SHM_DIR / "waypilot-control.json"
OVERLAY_PATH = SHM_DIR / "waypilot-overlay.json"


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    private_text(path, json.dumps(data))


def read_control() -> dict[str, Any]:
    if not CONTROL_PATH.is_file():
        return {"emergency_stop": False, "reason": "", "ts": 0.0}
    try:
        state = json.loads(CONTROL_PATH.read_text(encoding="utf-8"))
        if isinstance(state, dict):
            return state
    except FileNotFoundError:
        return {"emergency_stop": False, "reason": "", "ts": 0.0}
    except Exception:
        pass
    # Damaged file: the user may have pressed stop, so never assume it is safe to act.
    return {"emergency_stop": True, "reason": "unreadable control file", "ts": 0.0}


def is_emergency_stopped() -> bool:
    return bool(read_control().get("emergency_stop", False))


def set_emergency_stop(stopped: bool, reason: str = "") -> dict[str, Any]:
    state = {"emergency_stop": bool(stopped), "reason": reason, "ts": time.time()}
    _atomic_write(CONTROL_PATH, state)
    publish_toast(
        f"EMERGENCY STOP ACTIVE ({reason or 'hotkey'}) — Press ⌃⌥U (Ctrl+Win+U) to resume"
        if stopped
        else "Resumed",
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


@contextmanager
def _edit_overlay() -> Iterator[dict[str, Any]]:
    """Change the overlay state under a lock, so that services do not erase each other's messages."""
    with private_stream(OVERLAY_PATH.with_suffix(".lock"), append=True) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cur = read_overlay()
        yield cur
        _atomic_write(OVERLAY_PATH, cur)


def publish_click_target(x: int, y: int, label: str = "", duration_s: float = 0.75, dry_run: bool = False) -> None:
    with _edit_overlay() as cur:
        cur["reticle"] = {
            "x": int(x),
            "y": int(y),
            "label": label[:48],
            "dry_run": dry_run,
            "ts": time.time(),
            "expires_at": time.time() + duration_s,
        }


def publish_toast(message: str, level: str = "info", duration_s: float = 3.0, kind: str = "", dry_run: bool = False,
                  audio: str = "") -> None:
    """Show a message in the overlay bar. See bar_view.py for the kinds; by default the level decides.

    audio is the recording being made, so that the bar can move with the voice.
    """
    now = time.time()
    with _edit_overlay() as cur:
        cur["toast"] = {
            "message": message[:320],
            "level": level,
            "kind": kind,
            "dry_run": dry_run,
            "audio": audio,
            "ts": now,
            "expires_at": now + duration_s,
        }


def start_countdown(text: str, seconds: float, dry_run: bool = False) -> str:
    """Show what is about to be typed and sent. Returns the id that the other functions need.

    The time runs from when the microphone hears something, because a "cancel" before that would be lost.
    """
    token = uuid.uuid4().hex
    with _edit_overlay() as cur:
        now = time.time()
        cur["countdown"] = {"id": token, "text": text[:700], "ts": now, "seconds": seconds, "ends_at": now + seconds, "dry_run": dry_run}
    return token


def answer_countdown(token: str, what: str, by: str = "", until: float = 0.0, talked_over: bool = False) -> None:
    """what: "hearing" (the microphone works, so the time starts), "deaf" (it does not), "speaking",
    "quiet" (that was no cancel), "talking" (no cancel until this time, and it goes on) or "cancel", which is final.
    talked_over: somebody said something else, in which a cancel may have been lost.
    """
    with _edit_overlay() as cur:
        count = cur.get("countdown") or {}
        if count.get("id") != token:
            return
        now = time.time()
        if talked_over:
            count["talked_over"] = True
        if what == "hearing":
            count.update(hearing=True, ts=now, ends_at=now + count["seconds"])
        elif what == "deaf":
            count["deaf"] = True
        elif what == "cancel":
            count.setdefault("cancelled_by", by)
        else:
            count["speaking"] = what != "quiet"
            if what != "speaking":
                count["judged_at"] = until or now  # everything said until then was no cancel


def cancel_countdown(by: str) -> bool:
    """Cancel whatever is counting down. False, and hardly any work, if nothing is."""
    if not (count := read_overlay().get("countdown")):
        return False
    answer_countdown(count["id"], "cancel", by)
    return True


def end_countdown(token: str) -> str | None:
    """Take the countdown away. Returns who cancelled it, or None if nobody did: from then on it is too late."""
    with _edit_overlay() as cur:
        count = cur.get("countdown") or {}
        if count.get("id") != token:
            return "lost"
        del cur["countdown"]
        return count.get("cancelled_by")


def request_typing() -> None:
    """Ask the overlay to open its type box, or to close it if it is open."""
    with _edit_overlay() as cur:
        cur["typing_at"] = time.time()


def clear_typing_request() -> bool:
    """Take the request away, and say whether there was one. The overlay does this when it opens the type box."""
    with _edit_overlay() as cur:
        return cur.pop("typing_at", None) is not None


def publish_npu_badge(badge: str) -> None:
    with _edit_overlay() as cur:
        cur["npu_badge"] = badge[:48]
        cur["badge_ts"] = time.time()


def is_dev_overlay_enabled() -> bool:
    cur = read_overlay()
    if "dev_mode" in cur:
        return bool(cur["dev_mode"])
    try:
        from waypilot.config import load_config
        return bool(load_config().control.dev_overlay)
    except Exception:
        return False


def set_dev_overlay(enabled: bool, clear_boxes: bool = True) -> bool:
    with _edit_overlay() as cur:
        cur["dev_mode"] = bool(enabled)
        if not enabled and clear_boxes:
            cur.pop("dev_boxes", None)
    publish_toast(
        "Developer Overlay ON (cyan=NPU icons, green=OCR text, ⌃⌥D to toggle)"
        if enabled
        else "Developer Overlay OFF",
        level="ok" if enabled else "info",
        duration_s=3.0,
    )
    return bool(enabled)


def has_visible_dev_boxes() -> bool:
    cur = read_overlay()
    db = cur.get("dev_boxes")
    if not isinstance(db, dict):
        return False
    now = time.time()
    return bool(db.get("items")) and now < float(db.get("expires_at", 0.0))


def temporarily_hide_dev_boxes(hide_s: float = 0.25) -> bool:
    """Briefly hide live dev boxes during screenshot capture so NPU/OCR never see drawn boxes."""
    if not has_visible_dev_boxes():
        return False
    with _edit_overlay() as cur:
        cur["dev_boxes_hidden_until"] = time.time() + max(0.05, float(hide_s))
    return True


def publish_dev_boxes(
    elements: list[Any],
    screen_size: tuple[int, int],
    region: str = "full",
    duration_s: float = 15.0,
    force: bool = False,
) -> bool:
    """Publish clickable NPU + OCR boxes to the live click-through Wayland HUD overlay."""
    if not force and not is_dev_overlay_enabled():
        return False
    items: list[dict[str, Any]] = []
    for el in elements[:120]:
        x1, y1, x2, y2 = el.bbox
        items.append({
            "id": int(el.id),
            "kind": str(el.kind),
            "label": str(el.label)[:36],
            "x1": int(x1),
            "y1": int(y1),
            "x2": int(x2),
            "y2": int(y2),
            "cx": int(el.cx),
            "cy": int(el.cy),
            "score": round(float(el.score), 2),
        })
    with _edit_overlay() as cur:
        cur["dev_boxes"] = {
            "screen_w": int(screen_size[0]),
            "screen_h": int(screen_size[1]),
            "region": str(region),
            "expires_at": time.time() + float(duration_s),
            "items": items,
        }
        cur["dev_boxes_hidden_until"] = 0.0
    return True


def clear_dev_boxes() -> None:
    with _edit_overlay() as cur:
        cur.pop("dev_boxes", None)


def microphone_status(session: str, message: str) -> None:
    """A short lease prevents a dead listener leaving the indicator on indefinitely."""
    with _edit_overlay() as cur:
        current = cur.get("mic") or {}
        if message:
            if current.get("session") != session:
                current = {"session": session}
            current.update(message=message, expires_at=time.time() + 2.5)
            cur["mic"] = current
        elif current.get("session") == session:
            del cur["mic"]


def microphone_ack(session: str, *, mute: bool = False) -> None:
    """Only the visible HUD can acknowledge the current listener. Mute stays latched."""
    with _edit_overlay() as cur:
        mic = cur.get("mic") or {}
        if mic.get("session") == session:
            if mute:
                mic["mute"] = True
            else:
                mic["visible_at"] = time.time()


@contextmanager
def speech_playback() -> Iterator[None]:
    """Mark only playback time, never text. Concurrent players cannot clear each other's markers."""
    token = uuid.uuid4().hex
    now = time.monotonic()
    with _edit_overlay() as cur:
        active = {k: v for k, v in cur.get("speech_until", {}).items() if v > now}
        active[token] = now + 120  # recover if the player dies without cleanup
        cur["speech_until"] = active
    try:
        yield
    finally:
        with _edit_overlay() as cur:
            cur.setdefault("speech_until", {})[token] = time.monotonic() + 0.35  # speaker tail


def speech_active(overlay: dict[str, Any]) -> bool:
    now = time.monotonic()
    return any(until > now for until in overlay.get("speech_until", {}).values())
