"""Splits "open Chrome and go to youtube.com and search for cats" into its steps.

A sentence is only split where everything before the joining word is a complete command that Waypilot knows
exactly, and what follows starts like a command. "Search for cats and dogs" and "click Terms and Conditions" stay whole.
"""
from __future__ import annotations

import re
from collections.abc import Callable

_JOIN = re.compile(r"(?:\s*[,;.]\s*|\s+)(?:and then|and also|and|then|after that)\s+|\s*[,;]\s+|\.\s+(?=\S)", re.I)
_START = re.compile(
    r"^(?:(?:please|now|then|also)\s+)*(?:open|launch|start|switch|go|focus|click|double|right|tap|press|hit|type|scroll|search|google|set|turn|"
    r"raise|lower|increase|decrease|reload|refresh|close|select|choose|copy|paste|save|find|play|pause|show|look|wait|write|make|create|move|drag|tell|read|new tab)\b", re.I
)
_FREE_TEXT = re.compile(r"^\W*(?:please\s+)?(?:type|search|google)\b", re.I)
_WAIT_FOR = re.compile(r"^\W*(?:please\s+)?wait for\b", re.I)
_CLICK = re.compile(r"^\W*(?:please\s+)?(?:double[- ]?|right[- ]?)?(?:click|tap|press|hit)\b", re.I)


def joints(text: str) -> list[re.Match[str]]:
    """The joining words in a sentence."""
    return list(_JOIN.finditer(text))


def starts_a_step(text: str) -> bool:
    return bool(_START.match(text.strip()))


def leading(request: str, is_step: Callable[[str], bool]) -> tuple[list[str], str]:
    """(the exact steps at the start, the rest). The rest is empty only for an empty request."""
    text = request.strip()
    done: list[str] = []
    at = 0
    for m in _JOIN.finditer(text):
        if m.start() < at:
            continue
        left, right = text[at:m.start()].strip(), text[m.end():].strip()
        if not left or not _START.match(right):
            continue
        if (_CLICK.match(left) or _WAIT_FOR.match(left)) and len(re.findall(r"\w+", right)) < 2:
            continue  # a button can be called "Save and close"
        if _FREE_TEXT.match(left) and not (is_step(right) or leading(right, is_step)[0]):
            continue  # "search for how to cook and open a restaurant"
        if is_step(left):
            done.append(left)
            at = m.end()
    return done, text[at:].strip()


def agreed(before: str, now: str) -> str:
    """The words at the start that two readings of a growing recording have in common.

    The newest words are still uncertain, so only what was read the same way twice counts.
    """
    a, b = before.split(), now.split()
    n = 0
    while n < min(len(a), len(b)) and _plain(a[n]) == _plain(b[n]):
        n += 1
    return " ".join(b[:n])


def _plain(word: str) -> str:
    return re.sub(r"[^\w.]|\.$", "", word.lower())
