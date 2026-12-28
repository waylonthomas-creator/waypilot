"""Checks a brightness or volume change against what the user asked for.

Speech is sometimes misheard ("Set the brightness" as "Separateness"), and the model then
guesses. These checks are in code, so a wrong guess cannot change anything.
"""
from __future__ import annotations

import re
from collections.abc import Callable

MAX_VOLUME_RISE = 25  # points; a spoken request for more needs a yes

NAMES = {
    "volume": re.compile(r"\b(volume|sounds?|audio|loud\w*|quiet\w*|noisy|(un)?mute\w*|speakers?|music)\b", re.I),
    "brightness": re.compile(r"\b(bright\w*|dim\w*|dark\w*|backlight|screens?|displays?|monitors?)\b", re.I),
}
_FILLER = set("a an the it that this to by at me please just now percent and make set put turn change go".split())
# A request made only of these words continues the previous change: "a bit more", "back up to 50".
FOLLOW_UP = _FILLER | set(
    "bit little lot tad more less again further up down higher lower increase decrease raise reduce back undo "
    "no not oops wait sorry still too much enough half full max maximum minimum yes yeah ok okay".split()
)
YES = _FILLER | set("yes yeah yep yup sure ok okay do ahead confirm confirmed correct right fine i mean meant".split())


def only_words(text: str, allowed: set[str]) -> bool:
    words = re.findall(r"[a-z]+", text.lower())
    return bool(words) and all(w in allowed for w in words)


class LevelGuard:
    def __init__(self) -> None:
        self.request = ""
        self.spoken = False
        self.changed: tuple[str, int | None] | None = None  # (setting, value before this request)
        self.question = ""  # what to ask the user about the last refusal
        self.asked: int | None = None  # the volume that this request wanted and the user must confirm
        self._last_changed: tuple[str, int | None] | None = None
        self._last_asked: int | None = None

    def new_request(self, request: str, spoken: bool) -> None:
        self.request, self.spoken = request, spoken
        self._last_changed, self._last_asked = self.changed, self.asked
        self.changed = self.asked = None

    def confirmed_volume(self) -> int | None:
        """The volume that the previous request wanted, for a yes that needs no model."""
        return self._last_asked

    def refusal(self, setting: str, percent: int | None, change: int | None, volume_now: Callable[[], int | None]) -> str | None:
        """Why this change must not be made, or None if it may be."""
        self.question = ""
        if self._last_changed is not None and self._last_changed[1] is not None and self._last_changed == (setting, percent):
            return None  # puts back what the previous request changed

        named = {s for s, words in NAMES.items() if words.search(self.request)}
        if "volume" in named and not re.search(r"\b(bright|dim|dark|backlight)", self.request, re.I):
            named.discard("brightness")  # "the sound of the other screen"
        continues = not named and self._last_changed is not None and self._last_changed[0] == setting and only_words(self.request, FOLLOW_UP)
        confirms = not named and setting == "volume" and self._last_asked is not None and only_words(self.request, YES)
        if not (setting in named or continues or confirms):
            self.question = "Nothing was changed. Did you mean the screen brightness or the sound volume?"
            return (
                f"Nothing was changed: the request does not mention the {setting}, so it may have been misheard. "
                "Ask the user whether they mean the screen brightness or the sound volume, then stop."
            )

        if setting != "volume" or not self.spoken:
            return None
        now = volume_now()
        if now is None:
            return None
        goal = min(100, percent if percent is not None else now + (change or 0))
        before = self.changed[1] if self.changed is not None and self.changed[1] is not None else now
        if goal - before <= MAX_VOLUME_RISE or (self._last_asked is not None and goal <= self._last_asked):
            return None
        self.asked = goal
        self.question = f"Nothing was changed. Shall I raise the volume from {before} to {goal} percent?"
        return (
            f"Nothing was changed: this would raise the volume from {before} to {goal} percent. "
            "Ask the user to confirm that, then stop."
        )

    def record(self, setting: str, before: int | None) -> None:
        if self.changed is None or self.changed[0] != setting:
            self.changed = (setting, before)
