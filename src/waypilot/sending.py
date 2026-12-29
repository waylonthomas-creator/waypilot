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

from waypilot import trace
from waypilot.control_bus import answer_countdown, read_overlay

SHORTEST_S, LONGEST_S = 2.0, 15.0
WORDS_PER_S = 4.0  # an easy reading speed
MIC_S = 1.5  # opening the microphone takes about 0.2 s; after this long it is not going to work
STALLED_S = 0.5  # a working microphone never pauses for this long
GRACE_S = 0.3  # a "cancel" that starts at the last moment takes this long to be noticed
LAST_WORD_S = 0.7  # when the time is up during a sound, listen this much longer and then look whether it holds any words
SPEAKING_LIMIT_S = 5.0  # somebody is speaking when the time is up: wait this long to find out whether it is a cancel
KEEP_FRAMES = 40  # 0.8 s
BACKGROUND_S = 2.5  # nobody takes this long to say cancel, so longer speech is a television or a conversation

DEAF = "I can't hear you, so saying cancel would not work."
TALKED_OVER = "Somebody is speaking, so I could have missed a cancel."
_TYPES = r"\b(?:type|write|enter(?= [\"“'\w]))\b"
_SENDS = re.compile(rf"{_TYPES}.+?\b(?:(?:press|hit|tap)(?: the)? (?:enter|return)|(?:and|then) (?:enter|return|send|submit)|(?:send|submit) (?:it|that|this))\b", re.I | re.S)
_ASKS_TO_TYPE = re.compile(rf"{_TYPES}|\bfill (?:in|out)\b", re.I)
# "Council" and the like are what the speech model makes of an unclear "cancel".
_GO_ON = re.compile(r"\W*(?:yes|yeah|yep|yup|ok|okay)\W*", re.I)
_CANCEL = re.compile(
    r"\b(?:cancel\w*|council|counsel|cancer|consoles?|stop|no|nope|wait|don['’]?t|do not|never ?mind|hold on|abort|forget it|scratch that)\b", re.I
)

_ONLY_CANCEL = re.compile(
    r"\W*(?:(?:no|please|ok|okay|just|wait)\W+)*(?:cancel\w*|council|counsel|cancer|console|stop|top|wait|abort|never ?mind|forget|scratch|don['’]?t(?: send| type| do)?|do not(?: send| type| do)?|hold on|no)"
    r"(?:\W+(?:it|that|this|please|now|the message))*\W*", re.I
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

    Any short phrase does, because the speech model writes "stop" as "top" or "talk", and "wait" as "what".
    Asking again costs a moment, but a message that was sent stays sent.
    """
    if _CANCEL.search(heard.text):
        return True
    return 0 < len(heard.text.split()) <= 3 and not _GO_ON.fullmatch(heard.text)


def only_cancels(text: str) -> bool:
    """Whether this, said right after a cancel with the talk key, only says so again. "No, I meant hi" says more."""
    return not re.search(r"\w", text) or _ONLY_CANCEL.fullmatch(text) is not None


def listen_for_cancel(asr: Any, open_microphone: Callable[[], Any], new_gate: Callable[[], Any], still_wanted: Callable[[], bool]) -> None:
    """Listen while a countdown runs. Waits first until it starts, for as long as still_wanted() says so."""
    from waypilot.voice_asr import RATE

    while not (count := read_overlay().get("countdown")):
        if not still_wanted():
            return
        time.sleep(0.03)
    if not still_wanted():
        return  # a newer listener has this one
    token = str(count["id"])
    frame = RATE // 50 * 2  # bytes in 20 ms
    proc = None

    def _judge(pcm: bytes, goes_on: bool, until: float = 0.0) -> bool:
        until = until or time.time() - (KEEP_FRAMES * 0.02 if goes_on else 0.0)
        heard = asr.transcribe_pcm(np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768)
        cancelled = is_cancel(heard)
        # The speech model writes only the louder of two voices, so "no cancel" proves little while a television talks.
        # Not even a "yes" proves anything, because nobody has to say it here. Steady noise gives no words, and must not lead to a question.
        over = not cancelled and bool(heard.text.strip())
        trace.write(f"[countdown] heard {heard.text!r} in {len(pcm) / 2 / RATE:.1f} s of sound, confidence {getattr(heard, 'confidence', 0.0):.2f}: "
                    f"{'cancel' if cancelled else 'may have hidden a cancel' if over else 'no words'}")
        answer_countdown(token, "cancel" if cancelled else "talking" if goes_on else "quiet", by="voice", until=until, talked_over=over)
        return cancelled

    try:
        proc = open_microphone()
        fd = proc.stdout.fileno()
        gate, buf, hears, speaking = new_gate(), bytearray(), False, False
        looked_last = False
        last = time.monotonic()
        while (count := read_overlay().get("countdown") or {}).get("id") == token:
            if gate.frames and count.get("hearing") and not looked_last and time.time() >= float(count["ends_at"]) + LAST_WORD_S:
                # Steady noise never pauses, so do not wait for that. A word that began before the time was up is in here.
                looked_last = True
                if _judge(b"".join(gate.frames), True, until=float(count["ends_at"])):
                    return
            if not select.select([fd], [], [], 0.05)[0]:
                if hears and time.monotonic() - last > STALLED_S:
                    return
                continue
            chunk = os.read(fd, frame * 8)
            if not chunk:
                return
            last = time.monotonic()
            if not hears and any(chunk):  # a muted microphone sends only zeros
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
                    for old in range(len(segment) - KEEP_FRAMES * frame, len(segment), frame):
                        gate.feed(segment[old:old + frame])  # a word that was cut in two is heard again in one piece
                if segment:
                    speaking = bool(gate.frames)
                    if _judge(segment, speaking):
                        return
                elif speaking and not gate.frames:  # a click or a cough
                    speaking = False
                    answer_countdown(token, "quiet")
    finally:
        answer_countdown(token, "deaf")  # nothing, unless the countdown still runs without anybody listening
        if proc is not None:
            proc.kill()
            proc.wait()
            proc.stdout.close()
