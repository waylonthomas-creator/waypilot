"""Notices when the model says it did something without calling a tool.

After the same command two or three times, the model tends to repeat its earlier answer
instead of acting again. The wording of the request decides whether something had to be done.
"""
from __future__ import annotations

import re

# Tools that only look. A request to do something needs at least one call to any other tool.
LOOKING = {
    "see_screen", "zoom_region", "get_screen_state", "analyze_screen_flm", "inspect_crop", "npu_status",
    "list_windows", "system_info", "browser_list_tabs", "browser_get_elements", "browser_read_page",
    "read_clipboard", "find_recent_files", "get_debug_history", "list_workflows",
}

ACTION_NOTE = "[Action] This needs a tool call now, even if you did the same before. Earlier results do not count."
NOT_DONE = "I did not do that, and nothing was changed. Please try again."

_POLITE = re.compile(
    r"^(please|now|then|and|also|ok|okay|hey|hi|so|just|waypilot|(can|could|would|will) you|i want you to|i'd like you to)\b[\s,.]*", re.I
)
_VERB = re.compile(
    r"^(open|launch|close|quit|switch|focus|scroll|click|double[- ]click|right[- ]click|press|hit|hold|type|enter|paste|drag|"
    r"set|turn|raise|lower|increase|decrease|reduce|dim|brighten|mute|unmute|minimi[sz]e|maximi[sz]e|play|pause|"
    r"run|save|delete|remove|remember|move|navigate|select|refresh|reload|undo|repeat|"
    r"forget (?!it\b|that\b|about it\b)|go (to|back|forward|up|down)|make (it|the|this|that)|put (it|the|this|that)|bring|"
    r"do (it|that|this|the same))\b", re.I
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
