"""Lets the assistant change the watched monitor only when the user asked for it.

Left to itself, the model switches when it cannot find something, and then the overlay and the
screenshots suddenly concern a screen that the user is working on.
"""
from __future__ import annotations

import re

QUESTION = "I can't find that on this screen. Shall I look on the other one?"
OFFER = "Shall I look on the other one?"  # how QUESTION ends
REFUSED = (
    "Not switched: the user did not ask for another screen. Look again on this one, for example with zoom_region or by "
    "scrolling. If it is not here, say that you cannot find it on this screen and ask whether to look on the other one."
)

_SCREEN = r"(?:screens?|monitors?|displays?)"
_BUILT_IN = r"(?:built[- ]?in|internal|laptop|tablet)(?:'s)?"
_EXTERNAL = r"(?:tv|television|external)(?:'s)?"
_HDMI = r"hdmi(?:-\w+)*"
_BEFORE = r"(?:on|to|at|onto) (?:the |my )?"


def _names(kind: str) -> re.Pattern[str]:
    return re.compile(rf"\b{_BEFORE}{kind}\b|\b{kind} {_SCREEN}\b|^\W*(?:switch|swap|change) (?:to )?(?:the |my )?{kind}\b", re.I)


_TARGETS = [("built-in", _names(_BUILT_IN)), ("hdmi", _names(_HDMI)), ("external", _names(_EXTERNAL))]
_OTHER = re.compile(
    rf"\b(?:other|second|another|different) {_SCREEN}\b|\b(?:switch|swap|change) (?:to |the |my )*(?:next )?{_SCREEN}\W*$|\bswitch back\b", re.I
)


def requested_monitor(request: str) -> str:
    """What to pass to switch_monitor() for this request, or '' if it does not ask for another screen."""
    named = [target for target, words in _TARGETS if words.search(request)]
    if len(named) == 1:
        return named[0]
    return "other" if named or _OTHER.search(request) else ""


def without_screen(request: str) -> str:
    """The request without "on the TV" or "on the other monitor" at its end."""
    kind = rf"(?:(?:{_BUILT_IN}|{_EXTERNAL}|{_HDMI})(?: {_SCREEN})?|(?:other|second|another|different) {_SCREEN})"
    return re.sub(rf"\s+{_BEFORE}{kind}\W*$", "", request, flags=re.I)


def offers_other_screen(reply: str) -> bool:
    """True if the model ends its answer by offering to look on another screen."""
    last = re.split(r"(?<=[.!?])\s+", reply.strip())[-1]
    offers = re.search(r"\b(shall|should|would you|do you|want me|can i|could i|may i)\b", last, re.I)
    names = _OTHER.search(last) or any(words.search(last) for _target, words in _TARGETS)
    return last.endswith("?") and bool(offers and names)


class ScreenGuard:
    def __init__(self) -> None:
        self._request = ""
        self._switched = False
        self._asked_for = ""  # the request that ended in QUESTION
        self._last_asked_for = ""

    def new_request(self, request: str) -> None:
        self._request, self._switched = request, False
        self._last_asked_for, self._asked_for = self._asked_for, ""

    def asked(self, request: str = "") -> None:
        """QUESTION was put to the user at the end of this request, or of an earlier one that it continues."""
        self._asked_for = request or self._request

    def confirmed_request(self) -> str:
        """The request to carry out on the other screen if the user now says yes, or ''."""
        return self._last_asked_for

    def target(self, wanted: str) -> str:
        """The monitor to switch to, or '' if switching is not allowed."""
        if self._switched:
            return ""  # "other" a second time would switch back
        named = requested_monitor(self._request)
        # The model's own choice only counts if the user's words leave it open.
        return (wanted if named == "other" and wanted.strip() else named) if named else ""

    def may_offer(self) -> bool:
        """False if this request already moved to the other screen."""
        return not self._switched

    def record_switch(self) -> None:
        self._switched = True
