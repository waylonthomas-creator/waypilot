"""Reads a spoken "type hello and press enter" back to the user before it is typed and sent.

Enter sends messages and submits forms, which cannot be taken back, and speech can be misheard. So the overlay
bar shows what was heard for about two seconds, and it goes ahead unless the user cancels by voice or with a key.
The assistant shows the countdown (agent_daemon), and the hotkeys service listens for the cancel (listen_for_cancel).
"""
from __future__ import annotations

import os
import re
import select
import time
from collections.abc import Callable
from typing import Any

import numpy as np

from waypilot.control_bus import answer_countdown, read_overlay

SHORTEST_S, LONGEST_S = 2.0, 15.0
WORDS_PER_S = 4.0  # an easy reading speed
GRACE_S = 0.3  # a "cancel" that starts at the last moment takes this long to be noticed
SPEAKING_LIMIT_S = 5.0  # somebody is speaking when the time is up: wait this long to find out whether it is a cancel
BACKGROUND_S = 2.5  # nobody takes this long to say cancel, so longer speech is a television or a conversation

_TYPES = r"\b(?:type|write|enter(?= [\"“'\w]))\b"
_SENDS = re.compile(rf"{_TYPES}.+?\b(?:(?:press|hit|tap)(?: the)? (?:enter|return)|(?:and|then) (?:enter|return|send|submit)|(?:send|submit) (?:it|that|this))\b", re.I | re.S)
_ASKS_TO_TYPE = re.compile(rf"{_TYPES}|\bfill (?:in|out)\b", re.I)
# "Council" and the like are what the speech model makes of an unclear "cancel".
_CANCEL = re.compile(
    r"\b(?:cancel\w*|cancell?ing|council|counsel|cancer|stop|no|nope|wait|don['’]?t|do not|never ?mind|hold on|abort|forget it|scratch that)\b", re.I
)


def sends(request: str) -> bool:
    """True for "type hello and press enter": text that is typed and then sent."""
    return bool(_SENDS.search(request))


def asks_to_type(request: str) -> bool:
    return bool(_ASKS_TO_TYPE.search(request))


def read_seconds(text: str) -> float:
    """How long the user needs to read the text and to react."""
    return min(LONGEST_S, max(SHORTEST_S, len(text.split()) / WORDS_PER_S))


def is_enter(key: Any) -> bool:
    return str(key).strip().lower() in ("enter", "return", "kpenter")


def typed_letter(key: Any, request: str) -> bool:
    """True if this key is a part of the text that the user wants typed, rather than a key they want pressed."""
    name = str(key).strip().lower().removeprefix("shift+")
    if len(name) != 1 or not asks_to_type(request):
        return False
    asked = rf"\b(?:press|hit|hold|tap|push)(?: down)?(?: the)?(?: key| letter)? {re.escape(name)}(?!\w)|\b{re.escape(name)} key\b"
    return re.search(asked, request, re.I) is None


def is_cancel(heard: Any) -> bool:
    """Whether something said during the countdown means cancel.

    A short, unclear word counts too: asking again costs a moment, but a message that was sent stays sent.
    """
    if _CANCEL.search(heard.text):
        return True
    return bool(heard.problem and heard.text and len(heard.text.split()) <= 3)


def listen_for_cancel(asr: Any, open_microphone: Callable[[], Any], new_gate: Callable[[], Any], still_wanted: Callable[[], bool]) -> None:
    """Listen while a countdown runs. Waits first until it starts, for as long as still_wanted() says so."""
    from waypilot.voice_asr import RATE

    while not (count := read_overlay().get("countdown")):
        if not still_wanted():
            return
        time.sleep(0.03)
    token = str(count["id"])
    frame = RATE // 50 * 2  # bytes in 20 ms
    proc = None

    def _judge(pcm: bytes) -> bool:
        heard = asr.transcribe_pcm(np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768)
        cancelled = is_cancel(heard)
        answer_countdown(token, "cancel" if cancelled else "quiet", by="voice")
        return cancelled

    try:
        proc = open_microphone()
        fd = proc.stdout.fileno()
        gate, buf, hears, speaking = new_gate(), bytearray(), False, False
        while (read_overlay().get("countdown") or {}).get("id") == token:
            if not select.select([fd], [], [], 0.05)[0]:
                continue
            chunk = os.read(fd, frame * 8)
            if not chunk:
                return
            if not hears:
                hears = True
                answer_countdown(token, "hearing")  # only now does the bar say that a spoken cancel works
            buf.extend(chunk)
            while len(buf) >= frame:
                segment = gate.feed(bytes(buf[:frame]))
                del buf[:frame]
                if gate.frames and not speaking:
                    speaking = True
                    answer_countdown(token, "speaking")
                if len(gate.frames) * 0.02 >= BACKGROUND_S:
                    segment, gate = b"".join(gate.frames), new_gate()
                if segment:
                    speaking = False
                    if _judge(segment):
                        return
                elif speaking and not gate.frames:  # a click or a cough
                    speaking = False
                    answer_countdown(token, "quiet")
    finally:
        if proc is not None:
            proc.kill()
            proc.wait()
            proc.stdout.close()
