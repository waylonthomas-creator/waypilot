"""Turns "no, I meant Firefox" into the command that the user wanted, from the one before it."""
from __future__ import annotations

import re

from waypilot.desktop_ops import APP_ALIASES, _scan_desktop_entries
from waypilot.quick_commands import find_app

_NO = r"(?:(?:no|nope|wait|sorry|oops|actually|not (?:that|this)(?: one)?)\b[\s,.!]*)"
_MEANT = r"(?:(?:i|we) (?:meant|said|want(?:ed)?)(?: to)?|make (?:it|that)|(?:it )?should be|rather)\s+"
# "No, I meant Firefox" can be written "No, I'm at Firefox". Without the "no", or before a place, it means what it says.
_MISHEARD = r"i(?:['’]?m (?:at|ad)| met| mean)\s+(?!(?:home|work|school|lunch|the|my|your|his|her|our|their|bed|here|there|not)\b)"
_FIX = re.compile(rf"^\W*(?:{_NO}*{_MEANT}|{_NO}*(?:no|nope)\b[\s,.!]*{_NO}*(?P<misheard>{_MISHEARD})|(?:no|nope)\b[\s,.!]*{_NO}*)(?P<what>.+?)\W*$", re.I)
_NOT_A_NAME = re.compile(r"^(?:it|its|it's|that|that's|thats|this|i|i'm|you|we|he|she|they|there|is|was|yes|ok|okay|fine|good|great|thanks?|thank|nothing|"
                         r"never|problem|way|idea|more|need|worries|not|please|why|what|how|when|who|a|an)\b", re.I)
_MARKED = re.compile(rf"\b{_MEANT}", re.I)
_NOT_BUT = re.compile(r"^\W*not (?P<wrong>.+?)[\s,]+(?:but )?(?P<what>.+?)\W*$", re.I)
_COMMAND = re.compile(
    r"^(?:please )?(?:open|launch|start|switch to|go|focus|click|double|right[- ]click|tap|press|hit|type|scroll|search|google|set|turn|raise|lower|"
    r"increase|decrease|close|undo|copy|paste|reload|refresh|new tab|don'?t|do|stop|leave|take|find|show|read|write|save|delete|move|drag|select|"
    r"choose|summari[sz]e|minimi[sz]e|maximi[sz]e|mute|unmute|pause|zoom)\b", re.I
)
_OBJECT = re.compile(
    r"^(?P<verb>(?:please )?(?:open|launch|start|switch to|go to|focus|(?:(?:double|right)[- ])?click(?: on)?(?: the)?|tap|search (?:\w+ )?for|search|google|type))\s+(?P<object>.+?)\W*$", re.I
)
_THEN_ENTER = re.compile(r"[\s,]+(?:and |then )+(?:press|hit) (?:enter|return)\W*$", re.I)
_LEVEL = re.compile(r"\b(volume|brightness)\b", re.I)
_NUMBER = re.compile(r"^(?:to )?(\d{1,3})(?: ?%| percent)?$", re.I)
_OTHER = re.compile(rf"^\W*(?:{_NO}*(?:{_MEANT})?)?(?:click )?(?:the )?(?:other|next) one(?: please)?\W*$", re.I)


def other_one(request: str) -> bool:
    """True for "no, the other one"."""
    return bool(_OTHER.match(request))


def _fix(request: str) -> re.Match[str] | None:
    m = _FIX.match(request)
    if m and m["misheard"] and not find_app(re.sub(r"[\s.,!?]+$", "", m["what"]).lower(), APP_ALIASES, _scan_desktop_entries):
        return None  # "no, I'm at dinner"
    return m


def is_correction(request: str) -> bool:
    """True for anything that may stand for a corrected earlier command."""
    return not other_one(request) and bool(_fix(request.strip()) or _NOT_BUT.match(request))


def needs_context(request: str) -> bool:
    """A correction with no standalone action should never guess a subject after reset."""
    if other_one(request):
        return True
    match = _fix(request.strip().rstrip(".,!?"))
    if not match:
        return False
    what = match["what"].strip()
    return bool(re.search(r"\w", what)) and not _COMMAND.match(what) and not _NOT_A_NAME.match(what)


def rewrite(request: str, last: str) -> str:
    """The corrected command, or '' if this is not a correction of the last one."""
    text = request.strip()
    if other_one(text):
        return ""
    if not last or (m := _fix(text)) is None:
        m = _NOT_BUT.match(text) if last else None
        if m is None or m["wrong"].lower() not in last.lower():
            return ""
    what = re.sub(r"^the\s+(?=\w+$)", "", m["what"].strip(), flags=re.I)
    if _NOT_A_NAME.match(what):
        return ""
    if _COMMAND.match(what):
        return what
    if len(what.split()) > (12 if _MARKED.search(text) else 4):
        return ""  # "no, that is not what the page says ..." is a sentence, not a name
    if setting := _LEVEL.search(last):
        n = _NUMBER.match(what)
        return f"set {setting[1].lower()} to {n[1]}" if n else ""
    before = _OBJECT.match(last.strip())
    if before is None:
        return ""
    then = _THEN_ENTER.search(last) if before["verb"].lower().endswith("type") and not _THEN_ENTER.search(what) else None
    return f"{before['verb']} {what}{then[0] if then else ''}"
