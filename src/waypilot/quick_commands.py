"""Recognises a few exact commands that do not need the language model.

Only phrases with one possible meaning are taken: brightness and volume with a level, switching to
another screen, and opening or switching to an app that is known by exactly that name. Everything else, including
any extra word, goes to the model.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from waypilot.screen_guard import requested_monitor

STEP = 10  # for "volume up" without a number

_UNITS = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen"
_NUMBERS = {w: i for i, w in enumerate(_UNITS.split())}
_NUMBERS |= {w: 10 * i for i, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)} | {"hundred": 100}

_POLITE = re.compile(r"^(please|(can|could|would) you( please)?|(hey )?waypilot)[\s,]+", re.I)
_SETTING = r"(?:the )?(?:sound |screen )?(?P<setting>volume|brightness)"
_NUMBER = r"(?P<n>\d{1,3}|" + "|".join(_NUMBERS) + r")(?: ?%| percent)?"
_LEVEL = [re.compile(p) for p in (
    rf"(?:set|turn|change|put) {_SETTING} (?:(?:up|down) )?(?P<to>to) {_NUMBER}",
    rf"(?:turn|bring) (?:up|down) {_SETTING} (?P<to>to) {_NUMBER}",
    rf"(?:raise|increase|lower|decrease|reduce) {_SETTING} (?P<to>to) {_NUMBER}",
    rf"{_SETTING} (?:(?:up |down )?(?P<to>to) )?{_NUMBER}",
    rf"(?:turn |bring |put )?{_SETTING} (?P<way>up|down)(?: by {_NUMBER})?",
    rf"(?:turn|bring) (?P<way>up|down) {_SETTING}(?: by {_NUMBER})?",
    rf"(?P<way>raise|increase|lower|decrease|reduce) {_SETTING}(?: by {_NUMBER})?",
)]
_APP = re.compile(r"(?P<verb>open|launch|start|switch to|go to|focus)(?: up)? (?:the )?(?P<app>[\w .+-]+?)(?: app| application)?")


def _clean(request: str) -> str:
    text = re.sub(r"\s+", " ", request.strip().lower())
    text = _POLITE.sub("", text)
    return re.sub(r"[\s,]*(please)?[\s.!]*$", "", text)


def parse_level(request: str) -> dict[str, Any] | None:
    """Arguments for set_level, or None."""
    text = _clean(request)
    for pattern in _LEVEL:
        if (m := pattern.fullmatch(text)) is None:
            continue
        g = m.groupdict()
        n = None if g["n"] is None else _NUMBERS[g["n"]] if g["n"] in _NUMBERS else int(g["n"])
        if n is not None and n > 100:
            return None
        if g.get("way"):
            up = g["way"] in ("up", "raise", "increase")
            return {"setting": g["setting"], "change": (STEP if n is None else n) * (1 if up else -1)}
        return {"setting": g["setting"], "percent": n}
    return None


_SCREEN = re.compile(
    r"(?:switch|swap|change|go)(?: over)? (?:back|(?:back )?(?:to )?(?:the |my )?(?:(?:other|second|next|built[- ]?in|internal|laptop|tablet|tv|television|"
    r"external|hdmi)(?: (?:screen|monitor|display))?|(?:screen|monitor|display)s?))"
)


def parse_screen(request: str) -> str:
    """What to pass to switch_monitor(), or ''."""
    text = _clean(request)
    return requested_monitor(text) if _SCREEN.fullmatch(text) else ""


def parse_app(request: str) -> tuple[str, bool] | None:
    """(app as the user said it, whether it may be started), or None."""
    if (m := _APP.fullmatch(_clean(request))) is None:
        return None
    return m["app"], m["verb"] in ("open", "launch", "start")


def find_app(name: str, aliases: dict[str, list[str]], entries: Callable[[], list[dict[str, str]]]) -> set[str]:
    """The desktop ids or window classes that this exact name stands for; empty if unknown or ambiguous."""
    if name == "browser":
        return set()  # the user may have told Waypilot which one they mean
    if name in aliases:
        return {a.lower() for a in aliases[name]}
    ids = {e["id"].lower() for e in entries() if name in (e["name"].lower(), e["id"].lower())}
    return ids if len(ids) == 1 else set()


def app_call(request: str, aliases: dict[str, list[str]], entries: Callable[[], list[dict[str, str]]],
             windows: Callable[[], list[dict[str, Any]]]) -> tuple[str, dict[str, Any]] | None:
    """The tool call for "open Dolphin" or "switch to Chrome", or None."""
    if (parsed := parse_app(request)) is None:
        return None
    name, may_start = parsed
    if not (ids := find_app(name, aliases, entries)):
        return None
    if any(str(w.get("cls", "")).lower() in ids for w in windows()):
        return "focus_window", {"query": name}
    return ("launch_app", {"query": name}) if may_start else None
