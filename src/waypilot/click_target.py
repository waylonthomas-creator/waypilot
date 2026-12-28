"""Finds what the user wants to click by the words on the screen, and refuses blind clicks.

The language model tends to reuse a number or a position from an earlier picture. So a click needs a
look in the same request, a clear match is clicked without the model, and equal matches lead to a question.
"""
from __future__ import annotations

import difflib
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from typing import Any

_KIND = r"(?:buttons?|links?|tabs?|icons?|folders?|files?|menus?|options?|items?|fields?|check ?box(?:es)?|pages?|sections?)"
_START = re.compile(r"^(?:(?:please|now|then|and|ok|okay|so|just|hey|waypilot|(?:can|could|would|will) you)\b[\s,]*)+", re.I)
_CLICK = re.compile(r"(?:(?P<how>double|right|middle|left)[- ]?)?(?:click|tap)\b(?: on\b| at\b)?(?: (?:the|that|this)\b)?\s*(?P<name>.*)", re.I)
_PRESS = re.compile(rf"(?:press|hit|push|select|choose)(?: on)?(?: the)? (?P<name>.+ {_KIND}\b.*)", re.I)
_OPEN = re.compile(r"(?:open|go to|follow)(?: up)?(?: the)? (?P<name>(?!new\b|an?\b|my\b|another\b).+ (?:link|tab|folder|file|page|section|menu)\b.*)", re.I)
_HOME = re.compile(r"^(downloads?|documents?|desktop|music|pictures?|videos?|home|trash|projects?) folder\b", re.I)
_PAGE = r"(?:google chrome|chrome|browser|web ?page|page|web ?site|site)"
_CONTEXT = re.compile(rf" (?:in|on|from) (?:the |this |that |my )?(?P<where>{_PAGE}|screen|window)$", re.I)
_PAGE_WORD = re.compile(rf"\b(?:{_PAGE}|link|tab)\b", re.I)
_NO_NAME = re.compile(r"^(?:it|that|this|there|here|again|once|twice|one|the|on)?$", re.I)

_ORDER = {
    "first": 0, "1st": 0, "one": 0, "1": 0, "top": 0, "upper": 0, "header": 0, "second": 1, "2nd": 1, "two": 1, "2": 1,
    "third": 2, "3rd": 2, "three": 2, "3": 2, "fourth": 3, "4th": 3, "four": 3, "4": 3, "last": -1, "bottom": -1, "lower": -1, "footer": -1,
}
_ORDINAL = r"first|1st|top|upper|second|2nd|third|3rd|fourth|4th|last|bottom|lower|left|right"
_LEADING = re.compile(rf"^(?P<where>{_ORDINAL}) (?P<name>.+)$", re.I)
_TRAILING = re.compile(r"^(?P<name>.+?) (?:at|in|on|near) (?:the )?(?:very )?(?P<where>top|bottom|left|right|header|footer)(?: of .*)?$", re.I)
_BESIDE = r"(?:next to|beside|near|for|in the row (?:of|with|for)|in the|on the)"
_ANCHOR = re.compile(rf"^(?P<name>.+?) {_BESIDE} (?:the )?(?P<anchor>.+?)(?: (?:row|line))?$", re.I)
_PICKED = re.compile(rf"^(?:the )?(?:number )?(?P<where>{_ORDINAL}|one|two|three|four|[1-4])(?: one)?(?: please)?$", re.I)
_PICKED_BY = re.compile(rf"^(?:the )?(?:one )?{_BESIDE} (?:the )?(?P<anchor>.+?)(?: (?:row|line|one))?$", re.I)

_RISKY = re.compile(r"\b(delete|remove|erase|discard|buy|pay|purchase|order|checkout|send|submit|post|publish|reset|sign out|log out|unsubscribe|confirm)\b", re.I)
# Names with these words describe something rather than quote it.
_DESCRIBES = re.compile(
    rf"\b({_ORDINAL}|next|previous|result|results|video|image|picture|photo|icon|logo|item|ad|article|post|message|email|any|some\w*|latest|"
    r"newest|same|here|there|box|field|bar|arrow|cross|close|gear|avatar|profile|button that|link that|about|and|then|with)\b", re.I
)

# Buttons that often show a picture instead of the word, so that reading alone cannot rule them out.
_OFTEN_AN_ICON = re.compile(
    r"\b(settings|search|play|pause|stop|mute|unmute|volume|menu|home|back|forward|refresh|reload|share|like|heart|star|favou?rite|bookmark|"
    r"download|upload|minimi[sz]e|maximi[sz]e|plus|add|new|edit|delete|trash|bin|bell|notifications?|user|account|more|options|help|info|filter|"
    r"cart|basket|copy|print|attach|microphone|camera|calendar|map|full ?screen|x)\b", re.I
)


def key(text: str) -> str:
    """Letters and digits only: the OCR model often drops spaces, and speech has no punctuation."""
    return "".join(c for c in re.sub(r"\bdot\b", "", text.lower()) if c.isalnum())


@dataclass(frozen=True)
class Item:
    """Something that can be clicked: a box on the screen, or an element of a web page."""
    label: str
    id: int
    order: tuple[int, int]  # reading order: (row, x), or the place in the page
    bbox: tuple[int, int, int, int] | None = None
    letters: tuple[int, ...] = ()
    href: str = ""
    in_view: bool = True

    def aim(self, name: str) -> tuple[int, int] | None:
        """Where to click for these words, if they are only a part of a longer text."""
        if self.bbox is None or not name or key(name) == key(self.label) or len(self.letters) != len(self.label):
            return None
        places = [i for i, c in enumerate(self.label.lower()) if c.isalnum()]
        at = "".join(self.label[i].lower() for i in places).find(key(name))
        if at < 0:
            return None
        first, last = places[at], places[at + len(key(name)) - 1]
        return (self.letters[first] + self.letters[last]) // 2, (self.bbox[1] + self.bbox[3]) // 2


@dataclass(frozen=True)
class Try:
    name: str
    where: str = ""
    anchor: str = ""


@dataclass(frozen=True)
class Target:
    tries: tuple[Try, ...]
    button: str = "left"
    double: bool = False
    opening: bool = False  # "open the X folder" may also mean an app or a real folder
    on_page: bool = False
    words: str = ""  # as the user said it, without the verb

    @property
    def literal(self) -> bool:
        """The name is probably the text of the item itself."""
        return bool(self.tries) and len(self.words.split()) <= 4 and not _DESCRIBES.search(self.words)


    @property
    def missing_name(self) -> str:
        """The name to report as not found if no text on the screen matches, or '' if only the model can judge."""
        if not self.literal or self.opening or _OFTEN_AN_ICON.search(self.words):
            return ""
        name = [t.name for t in self.tries if not t.where and not t.anchor][-1]
        return "" if re.fullmatch(_KIND, name, re.I) else name


@dataclass
class Found:
    kind: str  # one, many (equally good), close (needs a yes), some (for the model to choose from), none
    items: list[Item] = field(default_factory=list)
    name: str = ""


def _tries(name: str) -> tuple[Try, ...]:
    out = [Try(name)]
    if m := _LEADING.match(name):
        out.append(Try(m["name"], m["where"].lower()))
    if m := _TRAILING.match(name):
        out.append(Try(m["name"], m["where"].lower()))
    if m := _ANCHOR.match(name):
        out.append(Try(m["name"], "", m["anchor"]))
    for t in list(out):
        short = re.sub(rf"\s*\b{_KIND}$", "", t.name, flags=re.I)
        if short != t.name:
            out.append(Try(short, t.where, t.anchor))
    return tuple(dict.fromkeys(t for t in out if key(t.name)))


def parse(request: str) -> Target | None:
    """What the request wants clicked, or None if it is not about clicking."""
    text = _START.sub("", re.sub(r"\s+", " ", request.strip()))
    text = re.sub(r"[\s,]*(please)?[\s.!]*$", "", text, flags=re.I)
    opening = False
    if (m := _CLICK.fullmatch(text)) is None and (m := _PRESS.fullmatch(text)) is None:
        if (m := _OPEN.fullmatch(text)) is None or _HOME.match(m["name"]):
            return None
        opening = True
    how = (m.groupdict().get("how") or "").lower()
    name, on_page = m["name"].strip(" \"'"), bool(_PAGE_WORD.search(m["name"]))
    if c := _CONTEXT.search(name):
        name = name[:c.start()]
    tries = () if _NO_NAME.match(name) else _tries(name)
    return Target(tries, how if how in ("right", "middle") else "left", how == "double", opening, on_page, name)


def _same_place(a: Item, b: Item) -> bool:
    if a.bbox is None or b.bbox is None:
        return bool(a.href) and a.href == b.href
    ax, ay = (a.bbox[0] + a.bbox[2]) // 2, (a.bbox[1] + a.bbox[3]) // 2
    bx, by = (b.bbox[0] + b.bbox[2]) // 2, (b.bbox[1] + b.bbox[3]) // 2
    return (b.bbox[0] <= ax <= b.bbox[2] and b.bbox[1] <= ay <= b.bbox[3]) or (a.bbox[0] <= bx <= a.bbox[2] and a.bbox[1] <= by <= a.bbox[3])


def _distinct(items: Iterable[Item]) -> list[Item]:
    out: list[Item] = []
    for it in sorted(items, key=lambda i: i.order):
        if not any(_same_place(it, o) for o in out):
            out.append(it)
    return out


def _contains(name: str, label: str) -> bool:
    words = [re.escape(w) for w in re.findall(r"\w+", re.sub(r"\bdot\b", "", name.lower()))]
    if words and re.search(r"\b" + r"\W*".join(words) + r"\b", label.lower()):
        return True
    return len(key(name)) >= 6 and key(name) in key(label)


def _choose(t: Try, found: list[Item], items: list[Item]) -> list[Item]:
    """Narrow equal matches down by "first", "at the bottom" or "next to Beta report"."""
    if len(found) < 2:
        return found
    if t.where in ("left", "right"):
        if any(i.bbox is None for i in found):
            return found
        return [(min if t.where == "left" else max)(found, key=lambda i: i.order[1])]
    if t.where:
        n = _ORDER[t.where]
        return [found[n]] if n < len(found) else found
    if t.anchor:
        anchors = [i for i in items if i.bbox and key(i.label) == key(t.anchor)] or [i for i in items if i.bbox and _contains(t.anchor, i.label)]
        anchors = _distinct(anchors)
        if len(anchors) == 1 and anchors[0].bbox and all(i.bbox for i in found):
            _x1, y1, x2, y2 = anchors[0].bbox
            row = [i for i in found if i.bbox and y1 - 4 <= (i.bbox[1] + i.bbox[3]) // 2 <= y2 + 4]
            if row:
                return [min(row, key=lambda i: abs(i.order[1] - x2))]
    return found


def _joined(name: str, items: list[Item]) -> list[Item]:
    """Names that the reading step split in two, such as "Log" and "in". The first part stands for the whole."""
    out = []
    boxes = sorted((i for i in items if i.bbox), key=lambda i: i.bbox[0] if i.bbox else 0)
    for start in boxes:
        text, last = key(start.label), start
        while text and text != key(name) and key(name).startswith(text):
            _x1, y1, x2, y2 = last.bbox or (0, 0, 0, 0)
            after = [i for i in boxes if i.bbox and 0 <= i.bbox[0] - x2 <= y2 - y1 and y1 <= (i.bbox[1] + i.bbox[3]) // 2 <= y2]
            if not after or not key(after[0].label):
                break
            last = after[0]
            text += key(last.label)
        if last is not start and text == key(name):
            out.append(replace(start, label=name, letters=()))
    return out


def find(target: Target, items: list[Item]) -> Found:
    """The best match for the target among these items."""
    for t in target.tries:
        exact = _distinct(i for i in items if key(i.label) == key(t.name)) or _distinct(_joined(t.name, items))
        if len(exact) > 1 and not t.where:
            exact = [i for i in exact if i.in_view] or exact
        if exact:
            exact = _choose(t, exact, items)
            return Found("one" if len(exact) == 1 else "many", exact, t.name)
    for t in target.tries:
        if len(key(t.name)) < 2 or re.fullmatch(_KIND, t.name, re.I):
            continue
        part = _choose(t, _distinct(i for i in items if _contains(t.name, i.label)), items)
        if not part and len(key(t.name)) >= 6:
            part = _distinct(i for i in items if difflib.SequenceMatcher(None, key(t.name), key(i.label)).ratio() >= 0.85)
        if part:
            risky = _RISKY.search(t.name) or _RISKY.search(part[0].label)
            return Found("some" if len(part) > 1 else "close" if risky else "one", part, t.name)
    return Found("none")


def related(name: str, label: str) -> bool:
    """Whether an item with this text can be what the user named."""
    a, b = key(name), key(label)
    if len(b) < 2 or a in b or b in a:
        return True
    shared = set(re.findall(r"\w{3,}", name.lower())) & set(re.findall(r"\w{3,}", label.lower()))
    return bool(shared) or difflib.SequenceMatcher(None, a, b).ratio() >= 0.6


def screen_items(elements: Iterable[Any], request: str = "") -> list[Item]:
    """The boxes of see_screen, without Waypilot's own words, which repeat the request on the screen."""
    out = []
    for e in elements:
        label = visible_text(e)
        own = re.match(r"\W*(dry run|waypilot|heard|clicked|i clicked)\b", label, re.I)
        if not e.clickable or not label or own or (request and key(request) in key(label)):
            continue
        out.append(Item(label, e.id, (e.cy // 24, e.cx), e.bbox, tuple(e.letters)))
    return out


def page_items(elements: Iterable[dict[str, Any]]) -> list[Item]:
    return [
        Item(str(e.get("text") or e.get("placeholder") or ""), int(e["id"]), (n, 0), href=str(e.get("href", "")), in_view=not e.get("below"))
        for n, e in enumerate(elements)
    ]


def visible_text(element: Any) -> str:
    """The text on a box, or '' for an icon without text."""
    label = str(element.label)
    if element.kind == "text":
        return label
    return label.partition(":")[2] if label.startswith("ui_icon:") else ""


def which_one(found: Found) -> str:
    if found.kind == "close":
        return f'The closest I can find is "{found.items[0].label[:60]}". Shall I click that?'
    return f'I see {len(found.items)} items called "{found.items[0].label[:40]}". Which one do you mean, counting from the top?'


class ClickGuard:
    """Holds what was seen in the current request, and the question that is still open."""

    def __init__(self) -> None:
        self._request = ""
        self.target: Target | None = None
        self._screen = False
        self.page: dict[int, str] = {}
        self.page_tab: Any = None
        self._open: Found | None = None
        self._open_target: Target | None = None

    def new_request(self, request: str, yes: Callable[[str], bool]) -> None:
        self._request = request
        self.changed()
        found, was, self._open, self._open_target = self._open, self._open_target, None, None
        self.target = (self._answer(request, found, was, yes) if found and was else None) or parse(request)

    @staticmethod
    def _answer(request: str, found: Found, was: Target, yes: Callable[[str], bool]) -> Target | None:
        text = re.sub(r"^(click|tap)( on)? ", "", re.sub(r"[\s.!]+$", "", request.strip()), flags=re.I)
        t = None
        if found.kind == "close":
            if yes(request):
                t = Try(found.items[0].label)
        elif m := _PICKED.match(text):
            t = Try(found.name, m["where"].lower())
        elif m := _PICKED_BY.match(text):
            t = Try(found.name, "", m["anchor"])
        return Target((t,), was.button, was.double, False, was.on_page, t.name) if t else None

    def asked(self, found: Found) -> None:
        self._open, self._open_target = found, self.target

    def saw_screen(self) -> None:
        self._screen = True

    def saw_page(self, elements: Iterable[dict[str, Any]], tab: Any) -> None:
        self.page = {i.id: i.label for i in page_items(elements)}
        self.page_tab = tab

    def changed(self) -> None:
        """Something was done, so numbers and positions seen before may be wrong now."""
        self._screen, self.page, self.page_tab = False, {}, None

    def refusal(self, tool: str, args: dict[str, Any], elements: Iterable[Any]) -> str | None:
        """Why this click must not happen, or None."""
        if tool in ("browser_click", "browser_fill"):
            wp_id = int(args["wp_id"])
            if wp_id not in self.page:
                return f"Not done: item {wp_id} was not seen on the web page just now. Call browser_get_elements first, then use a number from its answer."
            return self._wrong(self.page[wp_id]) if tool == "browser_click" else None
        if tool == "run_reflex_procedure" and not any(isinstance(s, dict) and s.get("op") == "click_xy" for s in args.get("steps") or []):
            return None
        numbers = set(re.findall(r"\d+", self._request))
        if tool == "click_xy" and {str(args.get("x")), str(args.get("y"))} <= numbers:
            return None  # the user gave the position
        if not self._screen:
            return "Not done: the screen was not looked at just now, so the position is a guess. Call see_screen first, then use what it shows."
        if tool == "click_element":
            hit = [e for e in elements if e.id == int(args["element_id"])]
        elif tool == "click_xy":
            x, y = int(args["x"]), int(args["y"])
            hit = [e for e in elements if e.bbox[0] <= x <= e.bbox[2] and e.bbox[1] <= y <= e.bbox[3] and visible_text(e)]
            hit = sorted(hit, key=lambda e: (e.bbox[2] - e.bbox[0]) * (e.bbox[3] - e.bbox[1]))[:1]
        else:
            return None
        return self._wrong(visible_text(hit[0])) if hit else None

    def _wrong(self, label: str) -> str | None:
        if self.target is None or not self.target.literal or any(related(t.name, label) for t in self.target.tries):
            return None
        return (
            f'Not clicked: that is "{label[:40]}", not "{self.target.words}". '
            "Tell the user that you cannot find it, or ask whether they mean something else that you see."
        )
