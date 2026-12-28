"""Asks before closing a window that the user did not name.

"Close this window" goes to whatever is in front, which may not be what the user is looking at,
least of all when the command was spoken from across the room.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from waypilot.desktop_ops import APP_ALIASES
from waypilot.level_guard import YES, only_words

_SAME_KEY = {"control": "ctrl", "meta": "super", "win": "super"}
CLOSES_WINDOW = [{"alt", "f4"}, {"ctrl", "q"}, {"ctrl", "shift", "q"}, {"ctrl", "shift", "w"}]
CLOSES_TAB = [{"ctrl", "w"}, {"ctrl", "f4"}]
_CLOSING_WORD = re.compile(r"\b(close|quit|exit|shut|end|kill)\b", re.I)
_FRONT = re.compile(
    r"^(please |now |waypilot[, ]+|(can|could|would) you )*(close|quit|exit)( (this|the|that|current|active|front))*"
    r"( (it|one|window|tab|app|application|program))?( now| please)?\W*$", re.I
)
_SAYS_YES = re.compile(r"\b(yes|yeah|yep|yup|sure|ok|okay|do|go ahead|confirm(ed)?|correct|right|fine)\b|\bclose it\b", re.I)
_CONFIRM = YES | {"close", "quit", "window", "tab", "one"}


def closing(combo: str) -> str:
    """'window' or 'tab' if this key combination closes one, otherwise ''."""
    keys = {_SAME_KEY.get(k, k) for k in (p.strip().lower() for p in combo.split("+")) if k}
    return "window" if keys in CLOSES_WINDOW else "tab" if keys in CLOSES_TAB else ""


def _lasting(title: str) -> str:
    """The title without the number of unread messages, which changes while the user answers."""
    return re.sub(r"^\s*\(\d+\+?\)\s*|(?<=^Inbox) \([\d,]+\)", "", title)


def app_name(cls: str) -> str:
    """'org.kde.dolphin' -> 'Dolphin', 'google-chrome' -> 'Google Chrome'"""
    return re.sub(r"[-_]+", " ", cls.rsplit(".", 1)[-1]).strip().title()


def names_app(request: str, cls: str) -> bool:
    """True if the request mentions the app by its name or by a usual name such as 'files'."""
    text, cls = request.lower(), cls.lower()
    own = {w for w in re.findall(r"[a-z0-9]{4,}", cls) if w not in ("desktop", "window")}
    usual = {name for name, targets in APP_ALIASES.items() if cls in (t.lower() for t in targets)}
    return any(re.search(rf"\b{re.escape(n)}\b", text) for n in own | usual)


def front_window_keys(request: str) -> str:
    """The keys for "close this window" or "close the tab", or '' if the request says anything else."""
    if not _FRONT.match(request.strip()):
        return ""
    return "ctrl+w" if re.search(r"\btab\b", request, re.I) else "alt+f4"


class CloseGuard:
    def __init__(self) -> None:
        self.request = ""
        self.question = ""
        self._asked_keys = self._may_press = ""
        self._asked: tuple[str, str, str, str] | None = None  # what the user was asked about in this request
        self._may_close: tuple[str, str, str, str] | None = None  # and in the previous one

    def new_request(self, request: str) -> None:
        self.request, self.question = request, ""
        self._may_close, self._asked = self._asked, None
        self._may_press, self._asked_keys = self._asked_keys, ""

    def _confirmed(self) -> bool:
        return self._may_close is not None and only_words(self.request, _CONFIRM) and bool(_SAYS_YES.search(self.request))

    def confirmed_keys(self) -> str:
        """The keys that the user has just said yes to, or ''."""
        return self._may_press if self._confirmed() else ""

    def refusal(self, combos: list[str], front_window: Callable[[], dict[str, Any]]) -> str | None:
        """Why these keys must not be pressed, or None if they may be."""
        self.question = ""
        kinds = [k for k in map(closing, combos) if k]
        if not kinds:
            return None
        front = front_window()
        cls, title = str(front.get("cls") or ""), str(front.get("caption") or "")
        if not (cls or title):
            self.question = "Nothing was closed, because I cannot tell which window is in front. Which one do you mean?"
            return self.question
        # A tab can change without the window ID changing. Keep the visible title too.
        window = (kinds[0], cls, str(front.get("id") or title), _lasting(title) if kinds[0] == "tab" else "")
        if len(kinds) == 1 and _CLOSING_WORD.search(self.request) and names_app(self.request, cls):
            return None
        if len(kinds) == 1 and window == self._may_close and self._confirmed():
            self._may_close = None  # one yes closes one window
            return None
        self._asked = window
        self._asked_keys = next(c for c in combos if closing(c))
        app = app_name(cls)
        what = f"{app}, \"{title[:60]}\"" if app and title else app or f'"{title[:60]}"'
        self.question = f"Nothing was closed. The window in front is {what}. Shall I close {'its current tab' if kinds[0] == 'tab' else 'it'}?"
        return f"{self.question} Ask the user exactly that, then stop."
