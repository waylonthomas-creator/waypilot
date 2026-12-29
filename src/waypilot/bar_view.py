"""What the overlay bar shows, worked out from the shared state. No GTK here, so it can be tested anywhere."""
from __future__ import annotations

import array
import math
import re
import sys
from dataclasses import dataclass
from typing import Any

# Kinds of message: what the bar looks like and how long it stays.
LISTENING, WORKING, ANSWER, QUESTION, PROBLEM = "listening", "working", "answer", "question", "problem"
IDLE, TYPING, STOPPED, PREVIEW, COUNTDOWN = "idle", "typing", "stopped", "preview", "countdown"  # states that are not messages
STICKY = {QUESTION, PROBLEM}  # these stay until they are answered, dismissed or replaced

COUNTDOWN_LEFT_S = 8.0  # one that is this much overdue was left behind by an assistant that stopped

_KIND_OF_LEVEL = {"info": WORKING, "ok": ANSWER, "danger": PROBLEM}


@dataclass(frozen=True)
class View:
    state: str = IDLE
    text: str = ""
    dry_run: bool = False
    yes_label: str = ""  # not empty: show buttons for yes and no
    stopped: bool = False
    message_id: float = 0.0
    audio: str = ""  # the recording being made, while listening
    mic_session: str = ""
    seconds: float = 0.0  # how long a countdown takes
    hint: str = ""  # beside the key that cancels it


def answer_seconds(text: str) -> float:
    """Long enough to read: 6 seconds, and more for long answers."""
    return min(20.0, max(6.0, 2.0 + len(text) * 0.06))


def yes_label(question: str) -> str:
    """The label for a question that a plain yes settles, or '' if it needs words."""
    asked = re.search(r"\bShall I ([^?]*)\?$", question.strip())
    if not asked:
        return ""
    return "Yes, close it" if asked.group(1).startswith("close") else "Yes"


def look(overlay: dict[str, Any], stopped: bool, typing: bool, now: float, dismissed: float = 0.0) -> View:
    """The bar for this moment. Typing hides messages; Emergency Stop hides everything except typing."""
    mic = overlay.get("mic") or {}
    session = str(mic.get("session", "")) if not stopped and now < mic.get("expires_at", 0) else ""
    if typing:
        return View(TYPING, stopped=stopped, mic_session=session)
    if stopped:
        return View(STOPPED, "Stopped. Nothing can click or type.", stopped=True)
    # A steady indicator avoids new compositor frames during silence.
    idle = View(PREVIEW, str(mic.get("message", "Voice preview")), mic_session=session) if session else View()
    count = overlay.get("countdown")
    if isinstance(count, dict) and now < float(count.get("ends_at", 0.0)) + COUNTDOWN_LEFT_S:
        return View(
            COUNTDOWN, " ".join(str(count.get("text", "")).split()), bool(count.get("dry_run")), message_id=float(count["ts"]), mic_session=session,
            seconds=float(count["seconds"]) if count.get("hearing") else 0.0, hint='cancels, or say "cancel"' if count.get("hearing") else "cancels",
        )
    toast = overlay.get("toast")
    if not isinstance(toast, dict) or not toast.get("message"):
        return idle
    kind = toast.get("kind") or _KIND_OF_LEVEL.get(str(toast.get("level")), WORKING)
    shown_at = float(toast.get("ts", 0.0))
    if kind in STICKY:
        if shown_at <= dismissed:
            return idle
    elif now >= float(toast.get("expires_at", 0.0)):
        return idle
    text = " ".join(str(toast["message"]).split())
    return View(
        kind, text, bool(toast.get("dry_run")), yes_label(text) if kind == QUESTION else "", message_id=shown_at,
        audio=str(toast.get("audio") or ""), mic_session=session,
    )


@dataclass(frozen=True)
class Ring:
    """The ring around the logo."""

    glow: float = 0.0  # 0 to 1
    turn: float | None = None  # where the light on the ring is, in turns. None: no light
    moving: bool = False  # False: this picture stays, so nothing needs to be drawn again


TURN_S = 1.6  # one round of the light
DONE_S = 0.9  # the glow after an answer
CLICK_S = 1.5  # longer than a click is shown
# How often the ring is drawn while it moves. Each time costs work, because KDE sends the whole screen again.
REDRAW_MS = {LISTENING: 50, WORKING: 83, ANSWER: 50, COUNTDOWN: 50}


def ring(state: str, age: float, voice: float | None = None, seconds: float = 0.0) -> Ring:
    """The ring, age seconds after the bar changed. It moves only while Waypilot listens or works, and once when done."""
    if state == LISTENING:
        # Without a voice level it breathes slowly.
        return Ring(0.5 - 0.35 * math.cos(age * math.pi) if voice is None else 0.12 + 0.88 * voice, moving=True)
    if state == WORKING:
        return Ring(turn=age / TURN_S % 1.0, moving=True)
    if state == COUNTDOWN and age < seconds:
        return Ring(turn=age / seconds, moving=True)  # one round is the time that is left to cancel
    if state == ANSWER and age < DONE_S:
        return Ring(math.sin(math.pi * (age / DONE_S) ** 0.6), moving=True)
    return Ring()


def may_move(overlay: dict[str, Any], now: float) -> bool:
    """Whether something in the overlay may be moving now."""
    clicked = float((overlay.get("reticle") or {}).get("ts", 0.0))
    return look(overlay, False, False, now).state in REDRAW_MS or now - clicked < CLICK_S


class VoiceMeter:
    """How loud the voice is, 0 to 1, from the end of the recording. It adapts to quiet microphones."""

    TAIL_BYTES = 1920  # 60 ms of 16 kHz mono, 16 bits
    QUIET = 0.004  # room noise must not look like a voice

    def __init__(self) -> None:
        self._loudest = 0.0
        self._level = 0.0

    def read(self, path: str) -> float | None:
        """The level now, or None if the recording cannot be read."""
        try:
            with open(path, "rb") as f:
                size = f.seek(0, 2)
                f.seek(max(0, size // 2 * 2 - self.TAIL_BYTES))
                pcm = array.array("h", f.read(self.TAIL_BYTES))
        except (OSError, ValueError):
            return None
        if sys.byteorder == "big":
            pcm.byteswap()
        if not pcm:
            return None
        mean = sum(pcm) / len(pcm)
        loud = math.sqrt(sum((s - mean) ** 2 for s in pcm) / len(pcm)) / 32768.0
        self._loudest = max(loud, self._loudest * 0.995, self.QUIET * 4)
        now = max(0.0, loud - self.QUIET) / (self._loudest - self.QUIET)
        self._level += (min(1.0, now) - self._level) * (0.6 if now > self._level else 0.2)  # quick up, slow down
        return self._level
