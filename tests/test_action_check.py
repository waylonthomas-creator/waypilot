"""Waypilot must not claim an action that no tool call made."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from waypilot import action_check, agent_daemon
from waypilot.agent_daemon import DAEMON_TOOLS_SCHEMA


@pytest.mark.parametrize("request_", [
    "Set brightness to 60%.", "scroll down", "Please open Dolphin", "Can you turn the volume up?", "volume 40",
    "Hey Waypilot, close this window", "make it brighter", "go back", "Do that again", "type hello", "Louder!",
    "Okay, now click Save", "remember that my editor is Kate",
])
def test_actions(request_):
    assert action_check.asks_for_action(request_)


@pytest.mark.parametrize("request_", [
    "What's my battery level at?", "Power profile.", "How do I open Dolphin?", "is the volume up?", "thanks",
    "make me a list of ideas", "Can you see the TV?", "How many processes are running?", "what did you set?",
    "a bit more", "yes", "forget it", "Tell me a joke", "Go on", "ok",
])
def test_not_actions_by_themselves(request_):
    assert not action_check.asks_for_action(request_)


@pytest.mark.parametrize("request_,question,action", [
    ("a bit more", False, True), ("again", False, True), ("once more", False, True), ("thanks", False, False),
    ("ok", False, False), ("yes", True, True), ("the brightness", True, True), ("no", True, False),
    ("never mind", True, False), ("no more, thanks", False, False),
])
def test_follow_ups(request_, question, action):
    assert action_check.asks_for_action(request_, after_action=True, after_question=question) is action


def test_looking_tools_exist():
    names = {t["function"]["name"] for t in DAEMON_TOOLS_SCHEMA}
    assert {"see_screen", "list_windows", "system_info"} <= names & action_check.LOOKING
    assert not action_check.LOOKING & {"set_level", "scroll", "launch_app", "focus_window", "switch_monitor", "remember_fact"}


@pytest.fixture
def engine(real_actions, set_live, monkeypatch):
    set_live("false")
    op = MagicMock()
    op.return_value.input.dry_run = True
    monkeypatch.setattr(agent_daemon, "ThreeSpeedOperator", op)
    monkeypatch.setattr(agent_daemon, "LocalVoiceTTS", MagicMock())
    monkeypatch.setattr(agent_daemon, "get_window_context_line", lambda: "")
    eng = agent_daemon.WarmAgentEngine()
    eng.seen = []

    def script(*replies):
        """Each reply is an answer, or the name of a tool to call."""
        left = list(replies)

        def ask(*_a):
            eng.seen.append(json.loads(json.dumps(eng.messages)))
            r = left.pop(0)
            if isinstance(r, dict):
                n = str(len(eng.seen))
                return {"role": "assistant", "tool_calls": [{"id": n, "function": {"name": r["tool"], "arguments": json.dumps(r["args"])}}]}
            return {"role": "assistant", "content": r}

        eng._ask_llm = ask
        eng.left = left

    eng.script = script
    return eng


SET_60 = {"tool": "set_level", "args": {"setting": "brightness", "percent": 60}}


def test_repeated_answer_is_sent_back_and_then_acts(engine):
    engine.script(SET_60, "Would set it to 60.")
    engine.run_goal("Set brightness to 60%.", False)
    engine.script("Would set it to 60.", SET_60, "Would set it to 60.")
    res = engine.run_goal("Set brightness to 60%.", False)
    assert engine.left == [] and "would_set" in res["log"]
    assert "[Check]" in engine.seen[-2][-1]["content"]
    assert "[Check]" not in json.dumps(engine.messages)


def test_claim_without_action_is_never_shown(engine):
    engine.script("Scrolled down.", "I scrolled down.")
    assert engine.run_goal("scroll down", False)["final"] == action_check.NOT_DONE
    assert engine.messages[-1] == {"role": "assistant", "content": action_check.NOT_DONE}


def test_looking_is_not_acting(engine, monkeypatch):
    monkeypatch.setattr(agent_daemon, "list_windows", lambda: [])
    engine.script({"tool": "list_windows", "args": {}}, "Dolphin is open.", "Dolphin is open.")
    assert engine.run_goal("open Dolphin", False)["final"] == "Nothing was changed. Dolphin is open."


@pytest.mark.parametrize("request_,replies,final", [
    ("What is 2 plus 2?", ["4."], "4."),
    ("open the thing", ["Which app do you mean?"], "Which app do you mean?"),
    ("open Foo", ["Opened.", "I did not open it: there is no such app."], "I did not open it: there is no such app."),
    ("scroll down", ["Done. Anything else?", "Done. Anything else?"], "Nothing was done yet. Anything else?"),
])
def test_answers_that_need_no_tool(engine, request_, replies, final):
    engine.script(*replies)
    assert engine.run_goal(request_, False)["final"] == final
    assert engine.left == []


def test_history_is_dropped_when_dry_run_is_switched(engine, set_live):
    engine.script(SET_60, "Would set it to 60.")
    engine.run_goal("Set brightness to 60%.", False)
    set_live("true")
    engine.script("Hi.")
    engine.run_goal("hello", True)
    assert "would_set" not in json.dumps(engine.seen[-1])


def test_reminder_is_forgotten_when_time_runs_out(engine):
    engine.script("Scrolled down.")
    ask = engine._ask_llm

    def ask_until_late(*a):
        if not engine.left:
            raise agent_daemon.OutOfTime
        return ask(*a)

    engine._ask_llm = ask_until_late
    assert engine.run_goal("scroll down", False)["ok"] is False
    assert "[Check]" not in json.dumps(engine.messages)
