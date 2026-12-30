"""Notices when the model says it did something without calling a tool.

After the same command two or three times, the model tends to repeat its earlier answer
instead of acting again. The wording of the request decides whether something had to be done.
"""
from __future__ import annotations

import json
import re
from typing import Any

from waypilot.desktop_ops import app_name
from waypilot.quick_commands import search_text

# Tools that only look. A request to do something needs at least one call to any other tool.
LOOKING = {
    "see_screen", "zoom_region", "get_screen_state", "analyze_screen_flm", "inspect_crop", "npu_status",
    "list_windows", "system_info", "browser_list_tabs", "browser_get_elements", "browser_read_page",
    "read_clipboard", "find_recent_files", "get_debug_history", "list_workflows", "wait_for_text",
}

TYPING = {"paste_text", "type_text"}

UNCLEAR_NOTE = "[Unclear] The request does not say what to act on. Do not guess: ask the user one short question."
LIVE_VALUE_NOTE = "[Live value] Call system_info now. Values from earlier answers are out of date."
ACTION_NOTE = "[Action] This needs a tool call now, even if you did the same before. Earlier results do not count."
WHICH_ONE = "Nothing was done. Which one do you mean?"
NOT_ASKED = "I had not asked you anything, so nothing was done."
LEFT_ALONE = "Okay, nothing was done."
NOT_DONE = "I did not do that, and nothing was changed. Please try again."

_POLITE = re.compile(
    r"^(please|now|then|and|also|ok|okay|hey|hi|so|just|waypilot|(can|could|would|will) you|i want you to|i'd like you to)\b[\s,.]*", re.I
)
_VERB = re.compile(
    r"^(open|launch|close|quit|switch|focus|scroll|click|double[- ]click|right[- ]click|press|hit|hold|type|enter|paste|drag|"
    r"set|turn|raise|lower|increase|decrease|reduce|dim|brighten|mute|unmute|minimi[sz]e|maximi[sz]e|play|pause|tick|untick|uncheck|"
    r"run|save|delete|remove|remember|move|navigate|select|refresh|reload|undo|repeat|"
    r"forget (?!it\b|that\b|about it\b)|go (to|back|forward|up|down)|make (it|the|this|that)|put (it|the|this|that)|bring|"
    r"take me to|do (it|that|this|the same))\b", re.I
)
_QUESTION = re.compile(r"^(what|how|why|is|are|was|were|does|did|which|where|when|who|should|am|has|have|tell|explain)\b", re.I)
_LEVEL = re.compile(r"\b(volume|sound|brightness|screen)\b.*(\d|\b(up|down|higher|lower|full|max\w*|half|off)\b)|\b(louder|quieter|brighter|dimmer|darker)\b", re.I)
_AGAIN = re.compile(r"\b(again|more|less|further|up|down|higher|lower|back|undo|another|same|repeat|continue|next|previous|twice)\b", re.I)
_YES = re.compile(r"^(yes|yeah|yep|yup|sure|correct|right|ok|okay|go ahead|do it)\b", re.I)
_NEVER_MIND = re.compile(r"\b(never ?mind|cancel|stop|nothing|thanks|thank you|forget it|no)\b", re.I)
_ADMITS = re.compile(r"\b(not|cannot|unable|nothing|\w+n['’]t)\b", re.I)


def asks_for_action(request: str, after_action: bool = False, after_question: bool = False) -> bool:
    """True if the request can only be met by doing something.

    after_action: the previous request asked for an action. after_question: Waypilot answered it with a question.
    """
    text = request.strip()
    while (m := _POLITE.match(text)) and m.end() < len(text):
        text = text[m.end():]
    if _QUESTION.match(text):
        return False
    if _VERB.match(text) or _LEVEL.search(text):
        return True
    if not after_action or len(text.split()) > 6:
        return False
    if after_question:  # "yes", "the brightness", "Dolphin"
        return not _NEVER_MIND.search(text) or bool(_YES.match(text))
    return bool(_AGAIN.search(text)) and not _NEVER_MIND.search(text)


_VAGUE = re.compile(r"\b(thing|things|stuff|something|whatever|thingy)\b", re.I)
_LIVE_VALUE = re.compile(r"\b(battery|charging|cpu|processor|processes|ram|memory (use|usage|left|free)|free memory|disk|storage|power (profile|mode))\b", re.I)


_CLAIM = re.compile(
    r"^\W*(done\b|dry run: i would\b|(i['’]d|i would|i['’]ll|i will)\s+(?!be\b|like\b|love\b|need\b|say\b|suggest\b|recommend\b|"
    r"guess\b|think\b|rather\b|prefer\b|have to\b)\w+)", re.I
)
_CLAIM_DONE = re.compile(r"^\W*(i['’]ve|i have)\s+(?!a\b|an\b|the\b|no\b|to\b|been\b|got\b|access\b|some\b|\d)\w+", re.I)


def claims_action(request: str, reply: str, looked: bool) -> bool:
    """True for "I'd set the volume to 60 percent", unless the user asked about it."""
    if _QUESTION.match(request.strip()) or _ADMITS.search(reply):
        return False
    # After looking something up, "I've found three files" is an answer.
    return bool(_CLAIM.match(reply)) or (not looked and bool(_CLAIM_DONE.match(reply)))


def is_vague(request: str) -> bool:
    """True for "open the thing": there is nothing to act on."""
    return bool(_VAGUE.search(request)) and len(request.split()) <= 5


def note_for(request: str, wants_action: bool) -> str:
    """What to tell the model beside the request itself."""
    if wants_action:
        return UNCLEAR_NOTE if is_vague(request) else ACTION_NOTE
    return LIVE_VALUE_NOTE if _LIVE_VALUE.search(request) else ""


class Failures:
    """Remembers which actions of a request failed and were not made good afterwards."""

    def __init__(self) -> None:
        self._open: dict[str, str] = {}
        self._questions: dict[str, str] = {}

    def add_result(self, tool: str, result: str, question: str = "") -> None:
        """question: what Waypilot itself should ask the user if this call failed."""
        if tool in LOOKING:
            return
        try:
            data = json.loads(result)
        except ValueError:
            return
        kind = "typing" if tool in TYPING else tool
        if isinstance(data, dict) and (data.get("error") or data.get("ok") is False):
            # The last sentences of an error can be advice for the model.
            why = re.sub(r"\s*(Call|Use|Try) (\w+_\w+|the tool).*$", "", str(data.get("error") or "No reason was given."), flags=re.S)
            why = why.replace("Tell the user this, then stop: ", "Please ")
            self._open[kind] = question or f"That did not work. {why}"
            if question:
                self._questions[kind] = question
        else:
            # Another way may have worked, such as focus_window after launch_app. But nothing
            # stands in for typing or for a level that was refused.
            if kind == "set_level":
                self._questions.pop(kind, None)
            self._questions.pop("switch_monitor", None)  # it was found on this screen after all
            self._open = {k: v for k, v in self._open.items() if k in ("typing", "set_level") and k != kind}

    def correct(self, reply: str) -> str:
        """The reply, or the truth if the reply hides a failure."""
        if self._questions:
            return " ".join(self._questions.values())
        if not self._open or is_only_a_question(reply) or _ADMITS.search(reply):
            return reply
        return " ".join(self._open.values())


_NEEDS_CONTEXT = re.compile(r"\b(it|that|them|same|undo|repeat|more|less|back|another|continue)\b", re.I)
_DROPPED = re.compile(r"^(no|ok|okay)?[\s,.]*(never ?mind|forget (it|that|about it)|cancel( that| it)?|nothing)\b[\s\w]{0,12}[.!]*$", re.I)


def is_bare_yes(request: str) -> bool:
    return bool(re.fullmatch(r"\W*(yes|yeah|yep|yup|sure|ok|okay|correct|right|go ahead|do it)([\s,]+(please|do it|go ahead))?\W*", request, re.I))


def is_bare_no(request: str) -> bool:
    return bool(re.fullmatch(r"\W*(no|nope|nah|don['’]?t)([\s,]+(no|thanks|thank you|please|don['’]?t))?\W*", request, re.I))


def stands_alone(request: str) -> bool:
    """True for an action that can be carried out without knowing what was said before."""
    return asks_for_action(request) and not _NEEDS_CONTEXT.search(request)


def is_never_mind(request: str) -> bool:
    return bool(_DROPPED.match(request.strip()))


def without_done(reply: str) -> str:
    """For a dry run: "Done, it would be 90 percent" without the "Done"."""
    rest = re.sub(r"^(done|all set|okay|ok)\b[\s.,!:;–—-]*", "", reply, flags=re.I)
    return rest[:1].upper() + rest[1:] if rest and rest != reply else reply


def would_do(tool: str, args: dict[str, Any]) -> str:
    """What a simulated call would have done, to follow "I would"."""
    a = args.get
    if tool == "set_level":
        setting = a("setting")
        where = f" on {a('monitor')}" if a("monitor") else ""
        if a("percent") is not None:
            return f"set the {setting} to {a('percent')} percent{where}"
        change = int(a("change") or 0)
        return f"{'raise' if change >= 0 else 'lower'} the {setting} by {abs(change)} percent{where}"
    if tool in TYPING:
        text = str(a("text") or "")
        shown = text if len(text) <= 60 else text[:60] + "..."
        return f'type "{shown}" in {app_name(str(a("window") or "")) or "the window in front"}' + (" and press Enter" if a("press_enter") else "")
    if tool == "scroll":
        return f"scroll {'up' if int(a('clicks') or 0) > 0 else 'down'}"
    if tool == "wait_for_text":
        return f'wait until "{a("text")}" {"is gone" if a("gone") else "appears"}'
    if tool == "drag":
        return f"drag from {a('x1')}, {a('y1')} to {a('x2')}, {a('y2')}"
    if tool == "run_reflex_procedure":
        return f"carry out {len(a('steps') or [])} quick steps"
    simple = {
        "launch_app": ("open {}", "query"), "focus_window": ("switch to {}", "query"), "open_url": ("open {}", "url"),
        "hold_key": ("press {}", "key"), "browser_navigate": ("open {} in Chrome", "url"),
        "browser_switch_tab": ("switch to the Chrome tab {}", "query"), "browser_click": ("click item {} in Chrome", "wp_id"),
        "browser_fill": ("fill in field {} in Chrome", "wp_id"), "run_workflow": ("run the saved workflow {}", "name"),
        "save_workflow": ("save the workflow {}", "name"), "delete_workflow": ("delete the workflow {}", "name"),
        "click_element": ("click item {} on the screen", "element_id"),
    }
    if tool in ("click_element", "browser_click") and a("label"):
        how = "double-click" if a("double") else f"{a('button')}-click" if a("button") in ("right", "middle") else "click"
        return f'{how} "{a("label")}"' + (" in Chrome" if tool == "browser_click" else "")
    if tool == "click_xy" and a("label"):
        return f'{"double-" if a("double") else ""}click "{a("label")}" at {a("x")}, {a("y")}'
    if tool == "click_xy":
        return f"{a('button') or 'left'}-click at {a('x')}, {a('y')}"
    if tool in ("open_url", "browser_navigate") and (search := search_text(str(a("url") or ""))):
        return f"search {search}" + (" in Chrome" if tool == "browser_navigate" else "")
    if tool in simple:
        phrase, key = simple[tool]
        return phrase.format(a(key))
    return f"use {tool}"


def step_text(tool: str, args: dict[str, Any]) -> str:
    """What the overlay bar says while this tool runs."""
    if tool in ("see_screen", "zoom_region", "get_screen_state", "analyze_screen_flm", "inspect_crop"):
        return "Looking at the screen"
    if tool == "wait_for_text":
        return f'Waiting until "{args.get("text")}" {"is gone" if args.get("gone") is True else "appears"}'
    if tool in LOOKING:
        return "Looking that up"
    try:
        step = would_do(tool, args)
    except (TypeError, ValueError):  # the model sent odd values, which the tool itself will refuse
        return "Working"
    return "Working" if step == f"use {tool}" else step[:1].upper() + step[1:]


ALREADY_THERE = ("These words were on the screen before the wait began, so this does not show that anything finished or changed. To notice the end of something "
                 "that is still running, wait with gone=true for words that are there only while it runs.")
NOT_WATCHING = ("[Waypilot] Nothing watches the screen after your answer. If the user wants to know when something happens, call see_screen if you need it and then wait_for_text now, "
                "with words that appear only when it is finished, or gone=true with words that are there only while it runs. Otherwise answer without promising to watch.")
CANNOT_WATCH = 'I could not tell which words to watch for, so I am not watching. You can say, for example, "wait until Downloading is gone".'


def promises_to_watch(reply: str) -> bool:
    """True for "I'll keep watching" or "I'll let you know when it is done". Nothing goes on after the answer."""
    return bool(re.search(
        r"\b(?:i['’]?ll|i will|i['’]?m going to)\s+(?:\w+\s+)?(?:(?:keep|continue)\s+(?:on\s+)?(?:watching|monitoring|checking|waiting|looking|an eye|to (?:watch|monitor|check|wait))"
        r"|(?:watch|monitor)\b|wait (?:until|till|for (?:it|the))\b|(?:let you know|tell you|notify you|alert you|inform you|update you)\s+(?:when|once|as soon as|if))"
        r"|\bi['’]?m (?:still |now )?(?:watching|monitoring)\b", reply, re.I
    ))


def dry_run_answer(steps: list[str], reply: str = "") -> str:
    """Written by Waypilot itself, because the model tends to claim that a simulated action happened."""
    return f"Dry run: I would {', then '.join(dict.fromkeys(steps))}. {without_done(reply)}".rstrip()


def join_answers(answers: list[str]) -> str:
    """One answer for several steps, with "Dry run: I would" only once."""
    start = "Dry run: I would "
    planned = [a[len(start):].rstrip(". ") for a in answers if a.startswith(start) and not a.endswith("?")]
    first = next((n for n, a in enumerate(answers) if a.startswith(start) and not a.endswith("?")), 0)
    before = answers[:first]  # what a wait found comes before what would follow it
    other = [a for a in answers[first:] if not a.startswith(start) or a.endswith("?")]
    return " ".join([*before, *([dry_run_answer(planned)] if planned else []), *other])


def after_others(answer: str, step: str) -> str:
    """This answer after steps that did work: it names the step that did not, and no longer says that nothing was done."""
    step = " and ".join(re.split(r"[\s,]+and then\s+", step.strip(" .,")))
    step = step if len(step) <= 80 else step[:80].rstrip() + "..."
    if answer == NOT_DONE:
        return f'I did not do this part: "{step}". Please try it again.'
    if answer.startswith("That did not work."):
        return f'This part did not work: "{step}".{answer.removeprefix("That did not work.")}'
    if m := re.match(r"Nothing was (?:changed|done)(?: yet)?\.\s*", answer):
        return f'I have not done this part: "{step}". {answer[m.end():]}'.rstrip()
    return answer


def names_a_workflow(request: str) -> bool:
    """Saving and deleting workflows needs more than the word "save", which is also the name of many buttons."""
    return bool(re.search(r"\b(workflows?|macros?|routines?|shortcuts?|automations?|steps|sequence)\b|\b(save|remember|store) (this|that|it|these|what)\b.*\bas\b"
                          r"|\b(delete|remove|forget) the saved\b", request, re.I))


def says_it_is_not_there(reply: str) -> bool:
    """True for "I can't find that button". After a look, that is an answer and not a missing action."""
    return bool(re.search(r"\b(can['’]?t|cannot|can not|don['’]?t|do not|couldn['’]?t|could not|didn['’]?t|did not) (see|find|locate|spot)\b|"
                          r"\b(is|are|was|were)(n['’]t| not) (visible|there|present|shown|on (the|this))\b|\bthere(['’]s| is| are) no\b", reply, re.I))


def is_only_a_question(reply: str) -> bool:
    return reply.rstrip().endswith("?") and len(re.findall(r"[.!?](?:\s|$)", reply)) == 1


def reminder(reply: str) -> str:
    return (
        f"[Check] You were about to answer {reply[:200]!r}, but in this request you have not called any tool that acts, "
        "so nothing has happened. Call the tool now. If you cannot, say that you did not do it, or ask the user one question."
    )


def honest(reply: str, looked: bool) -> str:
    """The answer to give when the model still has not acted after the reminder."""
    reply = reply.strip()
    if is_only_a_question(reply) or _ADMITS.search(reply):
        return reply
    if reply.endswith("?"):
        return "Nothing was done yet. " + re.split(r"(?<=[.!?])\s+", reply)[-1]
    return f"Nothing was changed. {reply}" if looked else NOT_DONE
