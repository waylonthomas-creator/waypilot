"""What the overlay bar shows, worked out from the shared state. No GTK here, so it can be tested anywhere."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

# Kinds of message: what the bar looks like and how long it stays.
LISTENING, WORKING, ANSWER, QUESTION, PROBLEM = "listening", "working", "answer", "question", "problem"
IDLE, TYPING, STOPPED = "idle", "typing", "stopped"  # states that are not messages
STICKY = {QUESTION, PROBLEM}  # these stay until they are answered, dismissed or replaced

_KIND_OF_LEVEL = {"info": WORKING, "ok": ANSWER, "danger": PROBLEM}


@dataclass(frozen=True)
class View:
    state: str = IDLE
    text: str = ""
    dry_run: bool = False
    yes_label: str = ""  # not empty: show buttons for yes and no
    stopped: bool = False
    message_id: float = 0.0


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
    if typing:
        return View(TYPING, stopped=stopped)
    if stopped:
        return View(STOPPED, "Stopped. Nothing can click or type.", stopped=True)
    toast = overlay.get("toast")
    if not isinstance(toast, dict) or not toast.get("message"):
        return View()
    kind = toast.get("kind") or _KIND_OF_LEVEL.get(str(toast.get("level")), WORKING)
    shown_at = float(toast.get("ts", 0.0))
    if kind in STICKY:
        if shown_at <= dismissed:
            return View()
    elif now >= float(toast.get("expires_at", 0.0)):
        return View()
    text = " ".join(str(toast["message"]).split())
    return View(
        kind, text, bool(toast.get("dry_run")), yes_label(text) if kind == QUESTION else "", message_id=shown_at
    )
