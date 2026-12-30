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

_KIND = r"(?:buttons?|links?|tabs?|icons?|folders?|files?|menus?|options?|items?|fields?|check ?box(?:es)?|pages?|sections?|drop-?downs?|toggles?|switch|size|colou?r)"
_START = re.compile(r"^(?:(?:please|now|then|and|ok|okay|so|just|hey|waypilot|(?:can|could|would|will) you)\b[\s,]*)+", re.I)
_CLICK = re.compile(r"(?:(?P<how>double|right|middle|left)[- ]?)?(?:click|tap)\b(?: on\b| at\b)?(?: (?:the|that|this)\b)?\s*(?P<name>.*)", re.I)
_PRESS = re.compile(rf"(?:press|hit|push|select|choose)(?: on)?(?: the)? (?P<name>.+ {_KIND}\b.*)", re.I)
_OPEN = re.compile(r"(?:open|go to|take me to|follow)(?: up)?(?: the)? (?P<name>(?!new\b|an?\b|my\b|another\b).+ (?:link|tab|folder|file|page|section|menu|drop-?down)\b.*)", re.I)
# Without a word such as "link", the name must be exactly that of something on the page.
_CHOOSE = re.compile(r"(?P<verb>choose|select|pick|open|go to|take me to|follow|hit|press|push|tick|untick|check|uncheck)(?: up| on)?(?: the)? (?P<name>(?!new\b|an?\b|my\b|another\b|all\b|every\w*\b).+)", re.I)
_KEYS = re.compile(
    r"^(press|hit|push)( the)? (.*\b(enter|return|esc|escape|space|space ?bar|tab|backspace|delete|insert|home|end|page (up|down)|arrow|up|down|left|right|"
    r"ctrl|control|alt|shift|super|meta|win|windows|caps lock|print screen|key|f\d{1,2})\b.*|\S)$", re.I
)
_HOME_NAME = re.compile(r"^(downloads?|documents?|desktop|music|pictures?|videos?|home|trash|projects?)$", re.I)
_CLOSE = re.compile(r"(?:close|dismiss|hide|get rid of)(?: the| this| that)? (?P<name>.*\b(?:notice|banner|pop-?up|message|dialog|overlay|warning|ad)s?)", re.I)
_CLOSES = {"close", "dismiss", "nothanks", "notnow", "closethis", "closebanner", "closedialog", "closepopup", "closemessage"}
_REJECTS = {"rejectall", "reject", "decline", "declineall", "denyall", "deny", "rejectallcookies", "onlynecessary", "necessaryonly", "onlyessential", "essentialonly", "continuewithoutaccepting"}
_CROSS = {"x", "×", "✕", "✖", "✗"}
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
_SAYS = re.compile(r"^.*\b(?:it|that|which) (?:just )?says (?P<name>.+)$", re.I)  # "just below the search bar, it says Shopping"
_PLACE = re.compile(  # "in the middle of the article it says ..." is about what is written, not where to click
    r"^(?:(?:no|it['’]?s|it is|just|right|directly)[\s,]+)*(?:(?:below|under|underneath|above|next to|beside|near|between)\b"
    r"|(?:(?:at|in|on|to) )?(?:the )?(?:very |far )?(?:(?:left|right|top|bottom|middle|corner|upper|lower|side|hand)\b[ -]?)+"
    r"(?:of (?:the |this |my )?(?:screen|page|window))?[\s,]*(?:it|that|which)\b)", re.I
)
_LEADING = re.compile(rf"^(?P<where>{_ORDINAL}) (?P<name>.+)$", re.I)
_TRAILING = re.compile(r"^(?P<name>.+?) (?:at|in|on|near) (?:the )?(?:very )?(?P<where>top|bottom|left|right|header|footer)(?: of .*)?$", re.I)
_LOOKS = re.compile(r"^(?:(?:red|green|blue|yellow|orange|purple|pink|black|white|gr[ae]y|dark|light|big|small|little|large|round)\s+)+(?=\w)", re.I)
_BESIDE = r"(?:next to|beside|near|for|in the row (?:of|with|for)|in the|on the)"
_ANCHOR = re.compile(rf"^(?P<name>.+?) {_BESIDE} (?:the )?(?P<anchor>.+?)(?: (?:row|line))?$", re.I)
_PICKED = re.compile(rf"^(?:the )?(?:number )?(?P<where>{_ORDINAL}|one|two|three|four|[1-4])(?: one)?(?: please)?$", re.I)
_PICKED_BY = re.compile(rf"^(?:the )?(?:one )?{_BESIDE} (?:the )?(?P<anchor>.+?)(?: (?:row|line|one))?$", re.I)

_RISKY = re.compile(r"\b(delete|remove|erase|discard|buy|pay|purchase|order|checkout|send|submit|post|publish|reset|sign out|log out|unsubscribe|confirm)\b", re.I)
_AGREES = re.compile(r"\b(accept|agree|allow|consent|enable|subscribe|install)\b", re.I)
_ALIKE = [
    {"bell", "notification", "notifications"}, {"cart", "shoppingcart", "basket", "shoppingbasket", "bag", "shoppingbag"},
    {"gear", "cog", "settings", "preferences"}, {"search", "magnifier", "magnifyingglass"}, {"hamburger", "menu", "mainmenu"},
    {"account", "profile", "avatar", "myaccount", "profilepicture"},
]
_FILLER = set(
    "the a an of to on in at for from by is it this that these those here there any same one and then with about my your please result results item "
    "post article story entry headline icon logo image picture photo field box bar arrow symbol button buttons link links tab tabs folder folders file "
    "files menu option options page pages section checkbox check dropdown toggle switch size color colour next previous first second third fourth last top bottom left right upper lower".split()
)
_NTH = re.compile(rf"^(?:{_ORDINAL}|next|previous)\b", re.I)
# Names with these words describe something rather than quote it.
_DESCRIBES = re.compile(
    rf"\b({_ORDINAL}|next|previous|result|results|video|image|picture|photo|icon|logo|item|ad|article|post|message|email|any|some\w*|latest|"
    r"newest|same|here|there|box|field|bar|arrow|cross|close|gear|avatar|profile|button that|link that|about|and|then|with)\b", re.I
)

# Buttons that often show a picture instead of the word, so that reading alone cannot rule them out.
_OFTEN_AN_ICON = re.compile(
    r"\b(settings|search|play|pause|stop|mute|unmute|volume|menu|home|back|forward|refresh|reload|share|like|heart|star|favou?rite|bookmark|"
    r"shopping|gear|cog|hamburger|magnif\w+|download|upload|minimi[sz]e|maximi[sz]e|plus|add|new|edit|delete|trash|bin|bell|notifications?|user|account|more|options|help|info|filter|"
    r"cart|basket|copy|print|attach|microphone|camera|calendar|map|full ?screen|x)\b", re.I
)


def key(text: str) -> str:
    """Letters and digits only: the OCR model often drops spaces, and speech has no punctuation."""
    return "".join(c for c in re.sub(r"\bdot\b", "", text.lower()) if c.isalnum())


def content_words(name: str) -> list[str]:
    """The words that must be found on whatever is clicked. Empty for "the second result"."""
    words = [w for w in re.findall(r"\w+", name.lower()) if w not in _FILLER]
    return [w for w in words if w not in ("video", "videos", "search")] if _NTH.match(name) else words


def alike(name: str) -> set[str]:
    """Other names of the same symbol, such as "notifications" for "bell"."""
    short = "".join(content_words(name)) or key(name)
    return next((group for group in _ALIKE if short in group or key(name) in group), set())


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
    checked: bool | None = None  # for a checkbox or radio button of a web page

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
    exact: bool = False  # only an item with exactly this name will do
    closing: bool = False  # "close the cookie notice"
    spot: tuple[int, int] | None = None  # the user confirmed this place
    ticked: bool | None = None  # the state wanted by "tick" or "untick"
    scroll: bool = False  # the user agreed to look further down the page

    @property
    def literal(self) -> bool:
        """The name is probably the text of the item itself."""
        return bool(self.tries) and len(self.words.split()) <= 4 and not _DESCRIBES.search(self.words)


    @property
    def _maybe_an_icon(self) -> bool:
        words = content_words(self.words)
        if words == ["shopping"]:  # the name of a tab, but "shopping cart" and "the shopping icon" are pictures
            return bool(re.search(r"\b(icon|logo|symbol)\b", self.words, re.I))
        return all(_OFTEN_AN_ICON.fullmatch(w) for w in words)

    @property
    def missing_name(self) -> str:
        """The name to report as not found if no text on the screen matches, or '' if only the model can judge."""
        if not self.literal or self.opening or self._maybe_an_icon:
            return ""
        name = [t.name for t in self.tries if not t.where and not t.anchor][-1]
        return "" if re.fullmatch(_KIND, name, re.I) else name


@dataclass
class Found:
    kind: str  # one, many (equally good), close (needs a yes), some (for the model to choose from), none
    items: list[Item] = field(default_factory=list)
    name: str = ""
    spot: tuple[int, int] | None = None  # for something without text, or the box beside its label


def _tries(name: str) -> tuple[Try, ...]:
    out = [Try(name)]
    if m := _LEADING.match(name):
        out.append(Try(m["name"], m["where"].lower()))
    if m := _TRAILING.match(name):
        out.append(Try(m["name"], m["where"].lower()))
    if m := _ANCHOR.match(name):
        out.append(Try(m["name"], "", m["anchor"]))
    out += [Try(_LOOKS.sub("", t.name), t.where, t.anchor) for t in out if _LOOKS.match(t.name)]
    for t in list(out):
        short = re.sub(rf"\s*\b{_KIND}$", "", t.name, flags=re.I)
        if short != t.name:
            out.append(Try(short, t.where, t.anchor))
    return tuple(dict.fromkeys(t for t in out if key(t.name)))


def parse(request: str) -> Target | None:
    """What the request wants clicked, or None if it is not about clicking."""
    text = _START.sub("", re.sub(r"\s+", " ", request.strip()))
    text = re.sub(r"[\s,]*(please)?[\s.!]*$", "", text, flags=re.I)
    opening = exact = False
    ticked = None
    if m := _CLOSE.fullmatch(text):
        return Target((), closing=True, on_page=True, words=m["name"])
    if (m := _CLICK.fullmatch(text)) is None and (m := _PRESS.fullmatch(text)) is None:
        if (m := _OPEN.fullmatch(text)) is None:
            if (m := _CHOOSE.fullmatch(text)) is None or _KEYS.match(text) or _HOME_NAME.match(m["name"]):
                return None
            exact = True
            ticked = {"tick": True, "check": True, "untick": False, "uncheck": False}.get(m["verb"].lower())
        if _HOME.match(m["name"]):
            return None
        opening = True
    how = (m.groupdict().get("how") or "").lower()
    name, on_page = m["name"].strip(" \"'"), bool(_PAGE_WORD.search(m["name"]))
    if says := _SAYS.match(name):
        name = says["name"].strip(" \"'“”‘’")
    if c := _CONTEXT.search(name):
        name = name[:c.start()]
    tries = () if _NO_NAME.match(name) else _tries(name)
    return Target(tries, how if how in ("right", "middle") else "left", how == "double", opening, on_page, name, exact, ticked=ticked)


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


def _anchor(t: Try, items: list[Item]) -> Item | None:
    """The one thing on the screen that "next to ..." refers to."""
    found = [i for i in items if i.bbox and key(i.label) == key(t.anchor)] or [i for i in items if i.bbox and _contains(t.anchor, i.label)]
    found = _distinct(found)
    return found[0] if len(found) == 1 else None


def _counted(t: Try, items: list[Item]) -> Item | None:
    """For "the comments for the second story": the second of several items such as "42 comments"."""
    m = re.match(rf"({_ORDINAL}) \w+(?: \w+)?$", t.anchor, re.I)
    rows = _distinct(i for i in items if re.match(rf"\W*\d[\d.,]*k?\W*{re.escape(t.name)}\b", i.label, re.I)) if m else []
    n = _ORDER.get(m[1].lower(), 99) if m else 99
    return rows[n] if len(rows) >= 3 and n < len(rows) else None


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
        anchor = _anchor(t, items)
        if anchor and anchor.bbox and all(i.bbox for i in found):
            _x1, y1, x2, y2 = anchor.bbox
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


_ACTS = re.compile(r"^\W*(go|ok|apply|search|find|next|save|join|sign|log|register|continue|cancel|reset|clear|update|add|close)\b", re.I)
Framed = Callable[[tuple[int, int, int, int]], bool]
Beside = Callable[[tuple[int, int, int, int]], list[tuple[int, int, int, int]]]


def _name_part(name: str, label: Item) -> tuple[int, int, int, int] | None:
    """Where the name stands, if a label and the choice in the box next to it were read as one text: "Sort by Featured"."""
    if label.bbox is None or key(label.label) == key(name):
        return label.bbox
    places = [i for i, c in enumerate(label.label) if c.isalnum()]
    size = len(key(name))
    if len(label.letters) != len(label.label) or key("".join(label.label[i] for i in places[:size])) != key(name):
        return None
    last = places[size - 1]
    after = label.letters[places[size]] if len(places) > size else label.bbox[2]
    return label.bbox[0], label.bbox[1], (label.letters[last] + after) // 2, label.bbox[3]


def _drawn_box(name: str, label: Item, items: list[Item], beside: Beside | None) -> tuple[int, int] | None:
    """The middle of the drawn box that this label belongs to."""
    if beside is None or (words := _name_part(name, label)) is None:
        return None
    middles = [((i.bbox[0] + i.bbox[2]) // 2, (i.bbox[1] + i.bbox[3]) // 2, i.label) for i in items if i.bbox and i.label and i is not label]
    for box in beside(words):
        inside = [text for x, y, text in middles if box[0] <= x <= box[2] and box[1] <= y <= box[3]]
        if words != label.bbox:
            inside.append(label.label[len(name):])
        between = (words[2], words[1], box[0], words[3]) if box[0] > words[2] - (words[3] - words[1]) else (words[0], words[3], box[2], box[1])
        own_text = any(between[0] < x < between[2] and between[1] < y < between[3] for x, y, _text in middles)
        if not own_text and not any(r.search(text) for r in (_RISKY, _AGREES, _ACTS) for text in inside):
            return (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
    return None


def _box_beside(label: Item, items: list[Item], framed: Framed | None) -> Item:
    """For "the sort by dropdown": the box with the current choice, if the words are only a label next to it.

    Words that stand in a box are that box themselves, and what is beside it may be a button such as Delete.
    """
    if label.bbox is None or framed is None or framed(label.bbox):
        return label
    serious = (_RISKY, _AGREES, _ACTS)
    items = [i for i in items if i.bbox and not any(r.search(i.label) for r in serious)]
    x1, y1, x2, y2 = label.bbox
    height = y2 - y1
    right = [  # the boxes of neighbouring texts can overlap a little
        i for i in items if i.bbox and i.id != label.id and -0.7 * height <= i.bbox[0] - x2 <= 4 * height and i.bbox[0] > x1
        and y1 <= (i.bbox[1] + i.bbox[3]) // 2 <= y2
    ]
    below = [i for i in items if i.bbox and i.id != label.id and 0 <= i.bbox[1] - y2 <= 1.5 * height and abs(i.bbox[0] - x1) <= 1.5 * height]
    nearest = sorted(right, key=lambda i: i.bbox[0] if i.bbox else 0)[:1] + sorted(below, key=lambda i: i.bbox[1] if i.bbox else 0)[:1]
    return next((i for i in nearest if i.bbox and framed(i.bbox)), label)


def notice_boxes(target: Target, items: list[Item]) -> list[tuple[int, int, int, int]]:
    """Where the notice that must be closed says what it is about."""
    return [i.bbox for i in items if i.bbox and any(_contains(w, i.label) for w in content_words(target.words))]


def find(target: Target, items: list[Item], framed: Framed | None = None, beside: Beside | None = None) -> Found:
    """The best match for the target among these items.

    framed: tells whether a drawn box surrounds these words. beside: the drawn boxes next to these words.
    """
    in_a_box = bool(re.search(r"\b(drop-?down|field|box|list)$", target.words, re.I)) and not re.search(r"check ?box$", target.words, re.I)
    if target.closing:
        shut = _distinct(i for i in items if key(i.label) in _CLOSES)
        if shut:
            return Found("one" if len(shut) == 1 else "many", shut, shut[0].label)
        # A cross can also close a tab, or be a link to X. It must stand beside the notice, and needs a yes.
        near = notice_boxes(target, items)
        cross = _distinct(
            i for i in items if i.bbox and i.label.strip().lower() in _CROSS
            and any(b[1] - 80 <= (i.bbox[1] + i.bbox[3]) // 2 <= b[3] + 80 and b[0] - 80 <= i.bbox[0] for b in near)
        )
        if len(cross) > 1:  # tabs have crosses too, so the one in the same line wins
            cross = [i for i in cross if i.bbox and any(b[1] - 8 <= (i.bbox[1] + i.bbox[3]) // 2 <= b[3] + 8 for b in near)]
        if not cross and near:  # a drawn cross is often seen only as a small icon to the right of the words
            cross = _distinct(
                i for i in items if i.bbox and not i.label and max(i.bbox[2] - i.bbox[0], i.bbox[3] - i.bbox[1]) <= 80
                and any(b[1] - 80 <= (i.bbox[1] + i.bbox[3]) // 2 <= b[3] + 30 and b[2] <= i.bbox[0] <= b[2] + 800 for b in near)
            )
        if len(cross) == 1 and (b := cross[0].bbox):
            return Found("close", cross, target.words, ((b[0] + b[2]) // 2, (b[1] + b[3]) // 2))
        refuse = _distinct(i for i in items if key(i.label) in _REJECTS)
        return Found("close", refuse, refuse[0].label) if len(refuse) == 1 else Found("none")
    for t in target.tries:
        exact = _distinct(i for i in items if key(i.label) == key(t.name)) or _distinct(_joined(t.name, items))
        if len(exact) > 1 and not t.where:
            exact = [i for i in exact if i.in_view] or exact
        if t.anchor and (counted := _counted(t, items)):
            return Found("close", [counted], t.name)  # a row without the word would shift the count, so ask
        if exact and t.anchor and _anchor(t, items) is None:
            return Found("some", exact, t.name)  # "comments for the first story" is not just any "comments"
        if exact:
            exact = _choose(t, exact, items)
            if len(exact) == 1 and in_a_box:
                label = exact[0]
                if framed and label.bbox and not framed(label.bbox) and (spot := _drawn_box(t.name, label, items, beside)):
                    return Found("one", exact, t.name, spot)
                exact = [_box_beside(label, items, framed)]
            return Found("one" if len(exact) == 1 else "many", exact, t.name)
    for t in target.tries:
        same = alike(t.name)
        signs = _distinct(i for i in items if key(i.label) in same or (len(i.label.split()) <= 3 and any(_contains(s, i.label) for s in same)))
        if len(signs) == 1:
            return Found("one", signs, t.name)
    if target.exact:
        return Found("none")
    for t in target.tries:
        if len(key(t.name)) < 2 or re.fullmatch(_KIND, t.name, re.I):
            continue
        part = _choose(t, _distinct(i for i in items if _contains(t.name, i.label)), items)
        if not part and len(key(t.name)) >= 6:
            part = _distinct(i for i in items if difflib.SequenceMatcher(None, key(t.name), key(i.label)).ratio() >= 0.85)
        if part:
            risky = _RISKY.search(t.name) or (_RISKY.search(part[0].label) and len(part[0].label.split()) <= 4)
            lost = t.anchor and _anchor(t, items) is None
            if in_a_box and len(part) == 1 and not risky and (spot := _drawn_box(t.name, part[0], items, beside)):
                return Found("one", part, t.name, spot)
            return Found("some" if len(part) > 1 or lost else "close" if risky else "one", part, t.name)
    return Found("none")


def fit(name: str, label: str) -> str:
    """How well an item with this text matches what the user named: yes, partly or no."""
    wanted, a, b = content_words(name), key(name), key(label)
    if not wanted or a in b or b in alike(name) or difflib.SequenceMatcher(None, "".join(wanted), b).ratio() >= 0.75:
        return "yes"
    there = re.findall(r"\w+", label.lower())
    hits = [w for w in wanted if any(w == t or (min(len(w), len(t)) >= 4 and (w.startswith(t) or t.startswith(w))) for t in there)]
    several_steps = re.search(r"\b(and|then)\b", name, re.I)
    return "yes" if len(hits) == len(wanted) or (hits and several_steps) else "partly" if hits else "no"


def where_on_screen(spot: tuple[int, int], size: tuple[int, int]) -> str:
    row = ("top", "middle", "bottom")[min(2, max(0, 3 * spot[1] // max(1, size[1])))]
    column = ("left", "middle", "right")[min(2, max(0, 3 * spot[0] // max(1, size[0])))]
    return "in the middle" if row == column else f"at the {row} {column}" if "middle" not in (row, column) else f"at the {row if column == 'middle' else column}"


def looks_like_a_title(element: Any, elements: Iterable[Any]) -> bool:
    """Several words, and no larger text right above that it would belong to."""
    x1, y1, _x2, y2 = element.bbox
    height = y2 - y1
    above = [e for e in elements if e is not element and e.kind == "text" and 0 < y1 - e.bbox[1] <= 3.5 * height and abs(e.bbox[0] - x1) <= 2 * height]
    return element.kind == "text" and len(element.label.split()) >= 3 and all(e.bbox[3] - e.bbox[1] <= 1.12 * height for e in above)


def screen_items(elements: Iterable[Any], request: str = "", icons: bool = False) -> list[Item]:
    """The boxes of see_screen, without Waypilot's own words, which repeat the request on the screen.

    icons: include those without text.
    """
    out = []
    for e in elements:
        label = visible_text(e)
        own = re.match(r"\W*(dry run|waypilot|heard|clicked|i clicked)\b", label, re.I)
        if not e.clickable or not (label or icons) or own or (request and key(request) in key(label)):
            continue
        out.append(Item(label, e.id, (e.cy // 24, e.cx), e.bbox, tuple(e.letters)))
    return out


def page_items(elements: Iterable[dict[str, Any]]) -> list[Item]:
    return [
        Item(str(e.get("text") or e.get("placeholder") or ""), int(e["id"]), (n, 0), href=str(e.get("href", "")), in_view=not e.get("below"), checked=e.get("checked"))
        for n, e in enumerate(elements)
    ]


def visible_text(element: Any) -> str:
    """The text on a box, or '' for an icon without text."""
    label = str(element.label)
    if element.kind == "text":
        return label
    return label.partition(":")[2] if label.startswith("ui_icon:") else ""


def short_screen_list(elements: Iterable[Any]) -> str:
    """The boxes for the model, in about a third of the usual length: reading a long list takes it seconds."""
    lines = [f'{e.id} {visible_text(e)[:50] or "(icon)"} @{e.cx},{e.cy}' for e in elements if e.clickable]
    return "Boxes on the screen, as: element_id text @x,y\n" + "\n".join(lines)


def short_page_list(elements: Iterable[dict[str, Any]]) -> str:
    lines = [f'{e["id"]} {e.get("type") or e.get("role") or e.get("tag", "item")}: {str(e.get("text") or e.get("placeholder") or e.get("href") or "")[:60]}' for e in elements]
    return "Items on the web page, as: wp_id kind: text\n" + "\n".join(lines)


def which_one(found: Found, size: tuple[int, int] = (1, 1), closing: bool = False) -> str:
    if found.spot:
        place = f"the item {where_on_screen(found.spot, size)} of the screen"
        what = f'{place} may close the "{found.name}"' if closing else f'"{found.name}" may be {place}'
        return f"I can't read a name on it, but {what}. Shall I click it?"
    if found.kind == "close":
        return f'The closest I can find is "{found.items[0].label[:60]}". Shall I click that?'
    return f'I see {len(found.items)} items called "{found.items[0].label[:40]}". Which one do you mean, counting from the top?'


NO_WAY_TO_CLOSE = "I can't find a button that only closes it, so nothing was clicked."
SCROLL = "Shall I scroll down and look again?"


class ClickGuard:
    """Holds what was seen in the current request, and the question that is still open."""

    def __init__(self) -> None:
        self._request = ""
        self.said = ""  # the request that the target comes from; after a "yes" that is an earlier one
        self.target: Target | None = None
        self._screen = False
        self.question = ""  # to put to the user instead of a click that the model wanted
        self.page: dict[int, str] = {}
        self.page_tab: Any = None
        self.missed = False  # the previous click request found nothing
        self._open: Found | None = None
        self._open_target: Target | None = None

    def new_request(self, request: str, yes: Callable[[str], bool]) -> None:
        self._request, self.question = request, ""
        self.changed()
        found, was, self._open, self._open_target = self._open, self._open_target, None, None
        answer = self._answer(request, found, was, yes) if found and was else None
        # After "I can't find it", a description such as "just below the search bar, it says Shopping" is a new try.
        described = _PLACE.match(request.strip()) and _SAYS.match(request.strip(" .!")) if self.missed else None
        self.missed = False
        self.target = answer or parse(f"click {described['name']}" if described else request)
        if answer is None:
            self.said = request

    @staticmethod
    def _answer(request: str, found: Found, was: Target, yes: Callable[[str], bool]) -> Target | None:
        text = re.sub(r"^(click|tap)( on)? ", "", re.sub(r"[\s.!]+$", "", request.strip()), flags=re.I)
        t = None
        if found.kind == "scroll":
            return replace(was, scroll=True) if yes(request) else None
        if found.kind == "close":
            if yes(request) and found.spot:
                return Target((Try(found.name),), was.button, was.double, words=found.name, spot=found.spot)
            if yes(request):
                t = Try(found.items[0].label)
        elif m := _PICKED.match(text):
            t = Try(found.name, m["where"].lower())
        elif m := _PICKED_BY.match(text):
            t = Try(found.name, "", m["anchor"])
        return Target((t,), was.button, was.double, False, was.on_page, t.name) if t else None

    def words_for(self, element: Any) -> str:
        """The user's words that stand on this element, to aim at them within a longer text."""
        names = [t.name for t in self.target.tries] if self.target else []
        return next((n for n in names if key(n) and key(n) in key(visible_text(element))), "")

    def asked(self, found: Found) -> None:
        self._open, self._open_target = found, self.target or Target(())

    @property
    def asked_spot(self) -> tuple[int, int] | None:
        return self._open.spot if self._open else None

    def move_spot(self, spot: tuple[int, int]) -> None:
        if self._open and self._open.spot:
            self._open.spot = spot

    def saw_screen(self) -> None:
        self._screen = True

    def saw_page(self, elements: Iterable[dict[str, Any]], tab: Any) -> None:
        self.page = {i.id: i.label for i in page_items(elements)}
        self.page_tab = tab

    def changed(self) -> None:
        """Something was done, so numbers and positions seen before may be wrong now."""
        self._screen, self.page, self.page_tab = False, {}, None

    def refusal(self, tool: str, args: dict[str, Any], elements: Iterable[Any], size: tuple[int, int] = (1, 1)) -> str | None:
        """Why this click must not happen, or None."""
        if tool in ("browser_click", "browser_fill"):
            wp_id = int(args["wp_id"])
            if wp_id not in self.page:
                return f"Not done: item {wp_id} was not seen on the web page just now. Call browser_get_elements first, then use a number from its answer."
            return self._wrong(self.page[wp_id], None, size) if tool == "browser_click" else None
        if tool == "run_reflex_procedure" and not any(isinstance(s, dict) and s.get("op") == "click_xy" for s in args.get("steps") or []):
            return None
        numbers = set(re.findall(r"\d+", self._request))
        if tool == "click_xy" and {str(args.get("x")), str(args.get("y"))} <= numbers:
            return None  # the user gave the position
        if not self._screen:
            return "Not done: the screen was not looked at just now, so the position is a guess. Call see_screen first, then use what it shows."
        if tool == "click_element":
            elements = list(elements)
            hit = [e for e in elements if e.id == int(args["element_id"])]
            if not hit:
                return None  # click_element says so itself
            spot = (hit[0].cx, hit[0].cy)
        elif tool == "click_xy":
            elements = list(elements)
            spot = x, y = int(args["x"]), int(args["y"])
            hit = [e for e in elements if e.bbox[0] <= x <= e.bbox[2] and e.bbox[1] <= y <= e.bbox[3] and visible_text(e)]
            hit = sorted(hit, key=lambda e: (e.bbox[2] - e.bbox[0]) * (e.bbox[3] - e.bbox[1]))[:1]
        else:
            return None
        return self._wrong(visible_text(hit[0]) if hit else "", spot, size, bool(hit) and looks_like_a_title(hit[0], elements))

    def _wrong(self, label: str, spot: tuple[int, int] | None, size: tuple[int, int], title: bool = False) -> str | None:
        """Check what the model wants to click against the user's words."""
        target = self.target
        if target and target.spot:
            near = spot is not None and max(abs(spot[0] - target.spot[0]), abs(spot[1] - target.spot[1])) <= 20
            return None if near else "Not clicked: the user confirmed another place."
        if target and target.closing:
            if _AGREES.search(label):  # a quick yes must not accept every cookie
                self.question = NO_WAY_TO_CLOSE
                return "Not clicked: that accepts something, and the user only wants it closed."
            if key(label) in _CLOSES:
                return None
            return self._ask("" if spot and len(key(label)) < 2 else label or "an item without a name", spot if len(key(label)) < 2 else None, size)
        said = self.said.lower()
        for serious in (_AGREES, _RISKY):
            if (m := serious.search(label)) and len(label.split()) <= 6 and m[0].lower() not in said and not (target and any(key(t.name) == key(label) for t in target.tries)):
                return self._ask(label, None, size)
        if target is None or not target.tries:
            return None
        if len(key(label)) < 2 and label.strip().lower() not in _CROSS:
            if spot is None:
                return None
            return self._ask("", spot, size)
        if spot and not title and not any(content_words(t.name) for t in target.tries):
            return self._ask(label, None, size)  # "the second result": the model often miscounts in a picture
        fits = {fit(t.name, label) for t in target.tries}
        if "yes" in fits:
            return None
        if "partly" in fits or not target.literal:
            return self._ask(label, None, size)
        return (
            f'Not clicked: that is "{label[:40]}", not "{self.target.words}". '
            "Tell the user that you cannot find it, or ask whether they mean something else that you see."
        )

    def _ask(self, label: str, spot: tuple[int, int] | None, size: tuple[int, int]) -> str:
        words = self.target.words if self.target else ""
        found = Found("close", [Item(label, 0, (0, 0))], label or words, spot)
        self.question = which_one(found, size, bool(self.target and self.target.closing))
        self.asked(found)
        return "Not clicked: the user has to confirm this first."
