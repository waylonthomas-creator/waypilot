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
_CONFIRM = YES | {"close", "quit", "window", "tab", "one"}


def closing(combo: str) -> str:
    """'window' or 'tab' if this key combination closes one, otherwise ''."""
    keys = {_SAME_KEY.get(k, k) for k in (p.strip().lower() for p in combo.split("+")) if k}
    return "window" if keys in CLOSES_WINDOW else "tab" if keys in CLOSES_TAB else ""


def app_name(cls: str) -> str:
    """'org.kde.dolphin' -> 'Dolphin', 'google-chrome' -> 'Google Chrome'"""
    return re.sub(r"[-_]+", " ", cls.rsplit(".", 1)[-1]).strip().title()


def names_app(request: str, cls: str) -> bool:
    """True if the request mentions the app by its name or by a usual name such as 'files'."""
    text, cls = request.lower(), cls.lower()
    own = {w for w in re.findall(r"[a-z0-9]{4,}", cls) if w not in ("desktop", "window")}
    usual = {name for name, targets in APP_ALIASES.items() if cls in (t.lower() for t in targets)}
    return any(re.search(rf"\b{re.escape(n)}\b", text) for n in own | usual)


class CloseGuard:
    def __init__(self) -> None:
        self.request = ""
        self.question = ""
        self._asked: tuple[str, str] | None = None  # what the user was asked about in this request
        self._may_close: tuple[str, str] | None = None  # and in the previous one

    def new_request(self, request: str) -> None:
        self.request, self.question = request, ""
        self._may_close, self._asked = self._asked, None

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
        window = (kinds[0], str(front.get("id") or title))
        if len(kinds) == 1 and names_app(self.request, cls):
            return None
        if len(kinds) == 1 and window == self._may_close and only_words(self.request, _CONFIRM):
            self._may_close = None  # one yes closes one window
            return None
        self._asked = window
        app = app_name(cls)
        what = f"{app}, \"{title[:60]}\"" if app and title else app or f'"{title[:60]}"'
        self.question = f"Nothing was closed. The window in front is {what}. Shall I close {'its current tab' if kinds[0] == 'tab' else 'it'}?"
        return f"{self.question} Ask the user exactly that, then stop."
