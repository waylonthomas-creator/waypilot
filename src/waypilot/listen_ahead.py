"""Reads speech while the talk key is still held, and says which step can start already.

A step starts only if it opens or switches to a known app, if two readings in a row agree on it and on the
word after it, and if the sentence clearly goes on ("open Chrome and ..."). Everything else waits for the end.
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

from waypilot import quick_commands, steps
from waypilot.desktop_ops import APP_ALIASES, _scan_desktop_entries

EVERY_S = 0.35
# Recognising "open Chrome" at the start of "open Chrome settings" would open the wrong thing, so the
# joining word must have been heard, or a pause that was written as a comma or full stop.
_GOES_ON = re.compile(r"(?:[,.;]\s+|\s+)(?:and|then|and then)\s+\S|[,.;]\s+\S", re.I)
_TAKEN_BACK = re.compile(r"\b(no|wait|not|never ?mind|don'?t|actually|sorry|cancel|stop)\b", re.I)


def first_app(text: str, entries: Callable[[], list[dict[str, str]]] = _scan_desktop_entries) -> str:
    """The step at the start of an unfinished sentence that may run now, or ''."""
    if (m := _GOES_ON.search(text)) is None or _TAKEN_BACK.search(text):
        return ""
    step = text[:m.start()].strip()
    parsed = quick_commands.parse_app(step)
    return step if parsed and quick_commands.find_app(parsed[0], APP_ALIASES, entries) else ""


def follow(hear: Callable[[], Any], going: Callable[[], bool], start: Callable[[str], None], every_s: float = EVERY_S) -> None:
    """Keep reading until the key is released or a step has started."""
    before = ""
    while going():
        began = time.monotonic()
        try:
            heard = hear()
        except (OSError, ValueError):
            return  # the recording is gone
        text = "" if heard.problem else heard.text
        if (step := first_app(steps.agreed(before, text))) and going():
            start(step)
            return
        before = text
        time.sleep(max(0.05, every_s - (time.monotonic() - began)))
