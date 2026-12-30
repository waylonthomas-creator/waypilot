"""Recognises exact commands that do not need the language model.

Only phrases with one possible meaning are taken: brightness and volume with a level, switching to
another screen, opening or switching to an app that is known by exactly that name, websites, web searches,
scrolling, common browser buttons, single keys and typing. Everything else, including any extra word, goes to the model.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote_plus, unquote_plus

from waypilot.close_guard import closing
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


BROWSER = re.compile("chrom|firefox|browser|edge", re.I)
TERMINAL = re.compile("konsole|terminal|kitty|alacritty|wezterm|ghostty|xterm|foot|tilix", re.I)
_DOMAIN = r"(?:[a-z0-9-]+\.)+(?:com|org|net|io|dev|ai|edu|gov|co|uk|de|tv|app|info)(?:/\S*)?"
# Where a name leads, and how that site searches.
SITES = {
    "youtube": ("https://www.youtube.com", "https://www.youtube.com/results?search_query="),
    "google": ("https://www.google.com", "https://www.google.com/search?q="),
    "wikipedia": ("https://en.wikipedia.org", "https://en.wikipedia.org/w/index.php?search="),
    "github": ("https://github.com", "https://github.com/search?q="),
    "amazon": ("https://www.amazon.com", "https://www.amazon.com/s?k="),
    "reddit": ("https://www.reddit.com", "https://www.reddit.com/search/?q="),
    "gmail": ("https://mail.google.com", ""),
    "google maps": ("https://www.google.com/maps", "https://www.google.com/maps/search/"),
}
_SITE = "|".join(SITES)
_GO = re.compile(rf"(?:open|go to|visit|load|take me to|bring up)(?: up)? (?:the )?(?:(?P<domain>{_DOMAIN})|(?P<site>{_SITE})(?: website| site)?)")
# "Search lo-fi music" is as clear as "search for lo-fi music", unless the words name a place or a thing on the screen.
_FOR = (rf"(?:for |(?!(?:for|the|this|that|these|my|our|all|in|on|through|inside|within|it|here|again|online|{_SITE})\b"
        r"|(?:downloads|documents|inbox|bookmarks)\b|(?:(?:e-?)?mails?|history|photos|pictures|desktop|notes)(?:$| (?:from|by|in|with)\b)"
        r"|(?:.* )?(?:downloads|documents|inbox|bookmarks|(?:browser|browsing|search|download|clipboard|command) history)$"
        r"|(?:bar|box|button|field|icon|results?|settings|engine|menu|page|tab)$|.* for ))")
_SEARCH = [re.compile(p) for p in (
    rf"search (?:on )?(?P<site>{_SITE}|the web|the internet|online) for (?P<what>.+)",
    rf"search {_FOR}(?P<what>.+?) (?:on|in|with) (?P<site>{_SITE}|the web|the internet)",
    rf"search {_FOR}(?P<what>.+)",
    r"google (?P<what>(?!maps\b).+)",
)]
_ELSEWHERE = re.compile(r"\b(?:in|on|inside|within) (?:this|that|the|my|here)\b|\b(?:it|this|that)$|\b(?:files?|folders?|emails?|messages?)\b")
_SCROLL = re.compile(r"(?:scroll|page) (?P<way>up|down)(?: (?P<much>a bit|a little|a little bit|some more|more|a lot|again))?")
_BROWSER_KEYS = [(re.compile(p), keys) for p, keys in (
    (r"(?:open |make |create )?(?:a |another )?new tab|open another tab", "ctrl+t"),
    (r"(?:go to |switch to )?(?:the )?next tab", "ctrl+tab"),
    (r"(?:go to |switch to )?(?:the )?previous tab", "ctrl+shift+tab"),
    (r"go back(?: a page| one page)?", "alt+left"),
    (r"go forward(?: a page| one page)?", "alt+right"),
    (r"(?:reload|refresh)(?: (?:the|this) page)?", "f5"),
)]
_APP_KEYS = {
    "copy": "ctrl+c", "copy this": "ctrl+c", "copy that": "ctrl+c", "paste": "ctrl+v", "paste it": "ctrl+v", "select all": "ctrl+a",
    "select everything": "ctrl+a", "undo": "ctrl+z", "undo that": "ctrl+z", "redo": "ctrl+shift+z",
}
_KEY_NAMES = {
    "enter": "enter", "return": "enter", "escape": "esc", "esc": "esc", "tab": "tab", "space": "space", "the space bar": "space",
    "page down": "pagedown", "page up": "pageup", "up": "up", "down": "down", "left": "left", "right": "right", "home": "home", "end": "end",
}
_PRESS = re.compile(r"(?:press|hit)(?: the)? (?P<keys>.+?)(?: key)?")
_MODIFIER = {"control": "ctrl", "ctrl": "ctrl", "alt": "alt", "shift": "shift"}
_TYPE = re.compile(r"^type\s+(?P<text>.+)$", re.I | re.S)
_NOT_TEXT = re.compile(r"^(?:in|into|it|this|that|the (?:text|name|address|password|same)|my|a|an|something|here)\b|\b(?:in|into|to) (?:the|that|this|my|\w+'s) [\w ]+$", re.I)


def typed_text(request: str) -> str:
    """The text of "type hello", or '' if this is anything else or the text is only described."""
    if (m := _TYPE.match(_POLITE.sub("", request.strip()))) is None:
        return ""
    words = m["text"].strip()
    quoted = re.fullmatch(r"[\"“'‘](.+)[\"”'’][.!]?", words, re.S)
    if not quoted and _NOT_TEXT.search(words):
        return ""
    return quoted[1] if quoted else re.sub(r"(?<=\w)\.$", "", words)  # speech recognition ends every sentence with a full stop


def presses_enter(request: str) -> bool:
    m = _PRESS.fullmatch(_clean(request))
    return bool(m) and _key(m["keys"]) == "enter"


def _key(name: str) -> str:
    """The key combination for "enter" or "control shift t", or ''."""
    name = name.strip().replace("+", " ").replace(" arrow", "")
    if name in _KEY_NAMES:
        return _KEY_NAMES[name]
    *held, last = name.split()
    if held and all(h in _MODIFIER for h in held) and (last in _KEY_NAMES or re.fullmatch(r"[a-z0-9]|f\d{1,2}", last)):
        return "+".join([*(_MODIFIER[h] for h in held), _KEY_NAMES.get(last, last)])
    return ""


def site_in(caption: str) -> str:
    """The searchable site that a browser window shows, judged by its title, or ''."""
    page = re.sub(r"\s+[-—–]\s+(google chrome|chromium|mozilla firefox|[^-—–]*browser)\W*$", "", caption.lower())
    last = re.split(r"\s+[-—–|·:]\s+", page)[-1].strip()
    return last if last in SITES and SITES[last][1] else ""


def parse_visit(request: str) -> tuple[str, str] | None:
    """(address, the name of the site if it was named), or None."""
    text = re.sub(r"\s+dot\s+(?=\w)", ".", _clean(request))
    if (m := _GO.fullmatch(text)) is None:
        return None
    if domain := m["domain"]:
        return f"https://{domain}", next((name for name in SITES if domain.removeprefix("www.") in (f"{name}.com", f"{name}.org")), "")
    return SITES[m["site"]][0], m["site"]


def act_call(request: str, front: dict[str, Any] | None) -> tuple[str, dict[str, Any]] | None:
    """The tool call for scrolling, searching, typing and keys in the window that is in front, or None."""
    text = _clean(request)
    cls = str((front or {}).get("cls", ""))
    in_browser = bool(BROWSER.search(cls))
    if m := _SCROLL.fullmatch(text):
        clicks = {"a bit": 3, "a little": 3, "a little bit": 3, "a lot": 15}.get(m["much"] or "", 6)
        return "scroll", {"clicks": clicks if m["way"] == "up" else -clicks}
    for pattern in _SEARCH:
        if m := pattern.fullmatch(text):
            what, site = m["what"].strip(" \"'"), m.groupdict().get("site") or ""
            if _ELSEWHERE.search(what):
                return None
            if pattern is _SEARCH[2]:
                if not in_browser:
                    return None  # perhaps in the files or the text in front
                site = site_in(str((front or {}).get("caption", ""))) or "google"
            address = SITES.get(site, SITES["google"])[1]
            return ("open_url", {"url": address + quote_plus(what)}) if address else None
    if in_browser:
        for pattern, keys in _BROWSER_KEYS:
            if pattern.fullmatch(text):
                return "hold_key", {"key": keys}
    if not cls or TERMINAL.search(cls):
        return None  # a wrong word in a terminal does more harm, so the model looks at it first
    if text in _APP_KEYS:
        return "hold_key", {"key": _APP_KEYS[text]}
    if m := _PRESS.fullmatch(text):
        keys = _key(m["keys"])
        return ("hold_key", {"key": keys}) if keys and not closing(keys) else None
    if words := typed_text(request):
        return "paste_text", {"text": words, "window": cls}
    return None


def searches_here(request: str) -> bool:
    """True for "search for cats", which means the site that was opened just before."""
    text = _clean(request)
    return bool(_SEARCH[2].fullmatch(text)) and not _SEARCH[1].fullmatch(text) and not _ELSEWHERE.search(text)


def search_on(request: str, site: str) -> str:
    return f"{re.sub(r'[ .!?]+$', '', request.strip())} on {site}"


def search_text(url: str) -> str:
    """'YouTube for "lo-fi music"' for a results page, or ''. Naming the words lets the user notice a mishearing."""
    for name, (_home, results) in SITES.items():
        if results and url.startswith(results) and (words := unquote_plus(url[len(results):].partition("&")[0]).strip()):
            words = words if len(words) <= 80 else words[:80].rstrip() + "..."
            shown = {"youtube": "YouTube", "github": "GitHub"}.get(name, name.title())
            return f'{shown} for "{words}"'
    return ""


def done_text(tool: str, args: dict[str, Any]) -> str:
    if tool == "open_url":
        if search := search_text(args["url"]):
            return f"Searching {search}."
        site = re.sub(r"^https?://(www\.)?|[/?].*$", "", args["url"])
        return f"Searching {site}." if re.search(r"[?&/](q|k|search|search_query)=|/search/", args["url"]) else f"Opening {site}."
    if tool == "scroll":
        return f"Scrolled {'up' if args['clicks'] > 0 else 'down'}."
    if tool == "hold_key":
        return f"Pressed {args['key']}."
    if tool == "paste_text":
        return f'Typed "{args["text"][:60]}".'
    return "Done."
