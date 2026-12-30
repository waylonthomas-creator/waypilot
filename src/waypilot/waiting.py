"""Waits until words appear on the screen, or are gone, without the language model.

"Wait until Uploading is gone and click Publish", "when Save appears, click it", "click Next once it shows up".
Only words that can be read count: "wait until the download is finished" does not say what to look for, so the
model decides that and uses the same wait.
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from waypilot import steps
from waypilot.click_target import _KIND, Item, _joined, key

LIMIT_S = 600.0  # for a wait that the user asked for in so many words
POLL_S = 0.1
PAUSE_S = 0.5  # at least this long between two readings, and as long as the last one took: a video changes all the time
GONE_S = 1.0  # a page that redraws itself is empty for a moment
NEVER_S = 5.0  # words that should go away must have been there

_SHOWS = r"(?:(?:to )?(?:appears?|shows? up|shows|comes? up|pops? up|be visible|become visible)|(?:is|are) (?:there|visible|on (?:the |my )?screen|showing)|becomes visible)"
_GOES = (r"(?:(?:to )?(?:disappears?|go(?:es)? away|vanish(?:es)?|be gone|close|closes)|(?:is|are|has|have) (?:gone|disappeared|vanished)|"
         r"(?:is|are) (?:not|no longer) (?:there|visible|showing|on (?:the |my )?screen)(?: any ?more)?)")
_POLITE = r"\W*(?:(?:please|now|then|and|ok|okay|(?:can|could|would) you)\b[\s,]*)*"
_UNTIL = re.compile(rf"{_POLITE}wait (?:until|till|'?til|for) (?P<name>.+?) (?:(?P<shows>{_SHOWS})|(?P<goes>{_GOES}))(?: on (?:the |my )?screen)?", re.I)
_SAYS = re.compile(rf"{_POLITE}wait (?:until|till|'?til) (?:it|the (?:screen|page|window|button)) (?:says|shows|reads) (?P<name>.+)", re.I)
_SEE = re.compile(rf"{_POLITE}wait (?:until|till|'?til) (?:you|i|we) (?:can )?see (?P<name>.+)", re.I)
_FOR = re.compile(rf"{_POLITE}wait for (?P<name>(?:\S+ ){{0,3}}\S+)", re.I)
_WHEN = r"(?:when|once|as soon as)"
_WHEN_FIRST = re.compile(rf"^{_POLITE}{_WHEN} (?P<name>.+?) (?P<how>{_SHOWS}|{_GOES})(?:\s*,\s*(?:then )?|\s+(?:then )?)(?P<do>.+)$", re.I)
_WHEN_LAST = re.compile(rf"^(?P<do>.+?)[\s,]+{_WHEN} (?P<name>.+?) (?P<how>{_SHOWS}|{_GOES})\W*$", re.I)
_PRESS = r"(?:click|tap|press|hit|select|choose|double[- ]click|right[- ]click)(?: on)?"
_PRESS_IT = re.compile(rf"^(?P<do>{_POLITE}{_PRESS}) (?:it|that)\b", re.I)
_PRESS_NAME = re.compile(rf"^{_POLITE}{_PRESS} (?P<name>.+)$", re.I)
_WRITES = re.compile(r"\b(?:type|write|enter|search|google|say|dictate|paste|remember|save (?:that|this))\b", re.I)
_NOTHING_TO_READ = re.compile(
    r"^(?:it|its|that|this|there|these|those|they|he|she|you|me|us|him|her|everything|something|anything|nothing|all|"
    r"(?:the |this |that )?(?:page|web ?site|site|screen|window|app|program|next one|thing)|(?:a |the )?(?:while|bit|moment|minute|second|sec|little)\b.*|"
    r".*\b(?:seconds?|minutes?|hours?|secs?|mins?)|my (?:turn|signal|go)|further .*)$", re.I
)
_OTHER_SCREEN = re.compile(r"\b(?:other|second|left|right|hdmi|tv|built-in) (?:screen|monitor|display)\b", re.I)
_LABELLED = re.compile(r"^(?:the )?(?:words?|text|message|notice|label|title) (?=\S)|^(?:the|a|an) (?=\S)", re.I)
_STILL = r"(?:yet|currently|been|be|being|fully|completely|quite|properly|successfully|automatically|longer|even|ever|already)"
# The reader often drops the spaces: "Notyet connected".
_NOT = re.compile(rf"(?:\b(?:not|never|cannot)|n['’`]\s?t|\b(?:is|are|was|were|has|have|had|does|do|did|could|would|wo|ca)nt|\bno longer)\s*(?:{_STILL}\s*){{0,3}}$", re.I)
_NO = re.compile(r"\bno (?:\w+ )?$|\bno(?:devices?|phones?|printers?|networks?|internet|wi-?fi|bluetooth|displays?|monitors?|controllers?|headsets?|users?|accounts?|one|thing) ?$", re.I)
_SORT = re.compile(rf"(?<=\S) (?:{_KIND}|words?|texts?|messages?|notice|label|title|dialog|pop-?up|banner|window|bar)$", re.I)


@dataclass(frozen=True)
class Wait:
    name: str
    gone: bool = False


def _named(name: str) -> str:
    """The words to look for: "the Save button" is Save on the screen."""
    name = name.strip(" .,!?\"'“”‘’")
    if not name or _NOTHING_TO_READ.match(name) or _OTHER_SCREEN.search(name):
        return ""
    short = _SORT.sub("", _LABELLED.sub("", _LABELLED.sub("", name))).strip(" \"'“”‘’")
    short = re.sub(r"(?<=\d) per ?cent\b", "%", short, flags=re.I)
    return "" if _NOTHING_TO_READ.match(short) or re.fullmatch(_KIND, short, re.I) or not key(short) else short


def parse(request: str) -> Wait | None:
    """What the request waits for, or None if it is no wait or names nothing that can be read."""
    text = re.sub(r"[\s,]*(please)?[\s.!]*$", "", re.sub(r"\s+", " ", request.strip()), flags=re.I)
    if m := _UNTIL.fullmatch(text):
        return Wait(name, bool(m["goes"])) if (name := _named(m["name"])) else None
    if m := _SAYS.fullmatch(text) or _SEE.fullmatch(text):
        return Wait(name) if (name := _named(m["name"])) else None
    if (m := _FOR.fullmatch(text)) and not re.search(r" (?:to|is|are|has|have|until|and|or) ", f" {m['name']} ", re.I):
        return Wait(name) if (name := _named(m["name"])) else None
    return None


def in_order(request: str) -> str:
    """"When Save appears, click it" as "wait until Save appears and click Save". Anything else stays as it is."""
    text = request.strip()
    if (m := _WHEN_FIRST.match(text)) and steps.starts_a_step(m["do"]):
        wait, do = f"wait until {m['name']} {m['how']}", m["do"]
    elif (m := _WHEN_LAST.match(text)) and steps.starts_a_step(m["do"]) and not _WRITES.search(m["do"]):
        name, do = m["name"], m["do"]
        if name.lower() == "it":
            if (pressed := _PRESS_NAME.match(do)) is None:
                return request
            name = pressed["name"]
        wait = f"wait until {name} {m['how']}"
    else:
        wait, do = "", ""
        for m in steps.joints(text):
            if (known := parse(text[:m.start()])) and not known.gone and _PRESS_IT.match(text[m.end():]):
                wait, do = text[:m.start()].strip(), text[m.end():]
                break
        if not wait:
            return request
    if (what := parse(wait)) is None:
        return request
    if it := _PRESS_IT.match(do):
        if what.gone:
            return request  # what is gone cannot be clicked
        do = f"{it['do']} {what.name}{do[it.end():]}"
    return f"{wait} and {do}"


def _pieces_before(item: Item, items: list[Item]) -> list[Item]:
    """The texts right before this one in the same line, if the reading step split it there."""
    out: list[Item] = []
    while item.bbox and len(out) < 5:
        x1, y1, _x2, y2 = item.bbox
        left = [
            i for i in items if i.bbox and i.label and i.bbox[0] < x1 and -0.3 * (y2 - y1) <= x1 - i.bbox[2] <= (3 if _NOT.search(i.label) else 0.6) * (y2 - y1)
            and y1 <= (i.bbox[1] + i.bbox[3]) // 2 <= y2
        ]
        if not left:
            break
        item = max(left, key=lambda i: i.bbox[0] if i.bbox else 0)
        out.insert(0, item)
    return out


def _before(item: Item, items: list[Item]) -> str:
    """The text right before this one: in the same line, or the line above if that ends with "not yet"."""
    if pieces := _pieces_before(item, items):
        return " ".join(i.label.lower() for i in pieces) + " "
    if item.bbox is None:
        return ""
    x1, y1, x2, y2 = item.bbox
    for last in items:
        if last.bbox is None or not _NOT.search(last.label) or not -0.3 * (y2 - y1) <= y1 - last.bbox[3] <= y2 - y1:
            continue
        line = [*_pieces_before(last, items), last]
        text = " ".join(i.label.lower() for i in line)
        start = line[0].bbox[0] if line[0].bbox else last.bbox[0]
        if len(text.split()) >= 3 and start < x2 and x1 < last.bbox[2]:
            return text + " "
    return ""


def _denied(before: str, name: str) -> bool:
    """Whether the text before a name says the opposite: "Isn't connected", "Not yet fully connected", "No device connected"."""
    return bool(_NOT.search(before) or (re.search(r"ed\b", name, re.I) and _NO.search(before)))


def shows(name: str, items: Iterable[Item]) -> bool:
    """Whether these words can be read. "Connected" is not in "Disconnected", nor in "Not connected"."""
    items = list(items)
    words = [re.escape(w) for w in re.findall(r"[\w%]+", name.lower())]
    if not words:
        return False
    whole = re.compile(r"(?<!\w)" + r"\W*".join(words) + r"(?!\w)")
    for item in items:
        label = item.label.lower()
        found = [m.start() for m in whole.finditer(label)]
        if not found and len(words) > 1 and len(key(name)) >= 6 and key(name) in key(label):  # the reader often drops spaces
            first = re.search(r"\W*".join(map(re.escape, key(name))), label)
            found = [first.start() if first else 0]
        if found and any(not _denied(_before(item, items) + label[:at], name) for at in found):
            return True
    return any(not _denied(_before(i, items), name) for i in _joined(name, items))


def _one_letter_off(a: str, b: str) -> bool:
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1:
        return False
    same = next((i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y), len(a))
    return a[same:] == b[same + 1:] or a[same + 1:] == b[same + 1:]


def lingers(name: str, items: Iterable[Item]) -> bool:
    """Like shows(), but words with one misread letter are still there: "Jploading" does not mean that Uploading is gone."""
    items = list(items)
    if shows(name, items):
        return True
    wanted, size = key(name), len(re.findall(r"[\w%]+", name))
    if len(wanted) < 6:
        return False
    for item in items:
        label = item.label.lower()
        words = list(re.finditer(r"[\w%]+", label))
        for i in range(len(words) - size + 1):
            read = key("".join(w[0] for w in words[i:i + size]))
            if _one_letter_off(wanted, read) and not _denied(_before(item, items) + label[:words[i].start()], name):
                return True
    return False


def watch(seen: Callable[[], bool | None], gone: bool, limit_s: float, stopped: Callable[[], bool], sure: Callable[[], bool]) -> str:
    """Look until the words are there, or gone. Returns yes, late, never (they should go but were never there), blind or stopped.

    seen: whether the words can be read now, None if the screen cannot be seen. sure: whether words that are
    missing are really gone, and not only covered by another window.
    """
    started = time.monotonic()
    ever, missing_since, blind_since = False, None, None
    while True:
        if stopped():
            return "stopped"
        looked = time.monotonic()
        there = seen()
        now = time.monotonic()
        if stopped():
            return "stopped"
        if there is None:
            blind_since = blind_since or looked
            missing_since = None
            if now - blind_since > NEVER_S:
                return "blind"
        else:
            blind_since = None
            if there and not gone:
                return "yes"
            ever = ever or there
            if there or not sure():
                missing_since = None
            else:
                missing_since = missing_since or now
                if gone and ever and now - missing_since >= GONE_S:
                    return "yes"
                if gone and not ever and now - started >= NEVER_S:
                    return "never"
        if now - started >= limit_s:
            return "late"
        rest = time.monotonic() + max(PAUSE_S, now - looked)
        while time.monotonic() < rest and not stopped():
            time.sleep(POLL_S)
