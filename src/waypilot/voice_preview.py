"""Short-lived conversation for continuous preview. Only validated choices can enter context."""
from __future__ import annotations

import re
from dataclasses import dataclass

from waypilot import quick_commands
from waypilot.desktop_ops import APP_ALIASES
from waypilot.voice_asr import MIN_CONFIDENCE, Transcript

CONTEXT_SECONDS = 8.0
CANCEL = {"stop", "cancel", "cancel that", "never mind", "nevermind", "forget it", "scratch that"}
# Require a complete first command before using an inline correction. Never search prose for a command.
_CORRECTION = re.compile(
    r"(?:^|[\s,.;!—-]+)(?:no[, ]+i meant|i meant|actually(?:[, ]+make (?:it|that))?|make (?:it|that)|no|wait)[, ]+"
)
_RELATIVE = re.compile(r"(?:a (?:little|bit) )?(higher|lower|louder|quieter|brighter|dimmer)")
_DELTA = re.compile(r"(up|down|raise it|lower it)(?: by)? (.+)")
_APP_NAMES = {"console": "Konsole", "vscode": "VS Code", "lemonade": "Lemonade"}


@dataclass(frozen=True)
class Intent:
    subject: str
    value: int | str
    relative: bool = False

    def label(self) -> str:
        if isinstance(self.value, str):
            return f"{self.subject} {self.value}"
        amount = f"{self.value:+d} points" if self.relative else f"{self.value}%"
        return f"{self.subject.title()} {amount}"


def _direct(words: str) -> Intent | None:
    if level := quick_commands.parse_level(words):
        if "percent" in level:
            return Intent(level["setting"], level["percent"])
        return Intent(level["setting"], level["change"], True)
    app = quick_commands.parse_app(words)
    if app and app[0] in APP_ALIASES:
        name = _APP_NAMES.get(app[0], app[0].title())
        return Intent("Open" if app[1] else "Switch to", name)
    return None


def _replacement(previous: Intent, words: str) -> Intent | None:
    if direct := _direct(words):
        return direct
    if isinstance(previous.value, str):
        return _direct(f"{previous.subject.lower()} {words}") if words in APP_ALIASES else None
    return _direct(f"{previous.subject} {words}")


def _followup(previous: Intent, words: str) -> Intent | None:
    if words in {"same again", "do that again", "again"}:
        return previous
    if words.endswith(" instead"):
        return _replacement(previous, words.removesuffix(" instead"))
    if isinstance(previous.value, str):
        return None
    if match := _RELATIVE.fullmatch(words):
        direction = match[1]
        if direction in ("louder", "quieter") and previous.subject != "volume":
            return None
        if direction in ("brighter", "dimmer") and previous.subject != "brightness":
            return None
        return Intent(previous.subject, 5 if direction in ("higher", "louder", "brighter") else -5, True)
    if match := _DELTA.fullmatch(words):
        way = "up" if match[1] in ("up", "raise it") else "down"
        return _direct(f"{previous.subject} {way} by {match[2]}")
    if words.startswith("set it to "):
        return _replacement(previous, words.removeprefix("set it to "))
    if words in ("same for brightness", "same for volume") and not previous.relative:
        return Intent(words.split()[-1], previous.value)
    return None


def accepted_words(heard: Transcript) -> str:
    """A stricter gate than push-to-talk. An empty string never authorizes a command."""
    if heard.problem or heard.too_loud or heard.confidence < MIN_CONFIDENCE:
        return ""
    return " ".join(heard.text.lower().split()).rstrip(".!")


class Preview:
    """Keep one structured intent per listening session. No transcripts or desktop state."""

    def __init__(self) -> None:
        self.last: Intent | None = None
        self.until = 0.0

    def clear(self) -> None:
        self.last = None
        self.until = 0.0

    def describe(self, text: str, now: float) -> str:
        if now >= self.until:
            self.clear()
        words = " ".join(text.lower().split()).rstrip(".!")
        if not words or len(words) > 160 or any(c in words for c in '?“”"'):
            return ""
        if words in CANCEL:
            self.clear()
            return "Cancelled"
        intent = _direct(words)
        if not intent and (match := _CORRECTION.search(words)):
            before = words[:match.start()]
            source = _direct(before) if before else self.last
            after = words[match.end():].removesuffix(" instead")
            if not source:
                return ""
            if after in CANCEL:
                self.clear()
                return "Cancelled"
            intent = _replacement(source, after)
        elif not intent and self.last:
            intent = _followup(self.last, words)
        if not intent:
            return ""
        self.last, self.until = intent, now + CONTEXT_SECONDS
        return intent.label()
