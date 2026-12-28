"""The assistant looks at another monitor only when the user asked for it."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from waypilot import action_check, agent_daemon, screen_guard
from waypilot.screen_guard import QUESTION, requested_monitor


@pytest.mark.parametrize("request_,target", [
    ("Switch screens.", "other"), ("switch to the other screen", "other"), ("click Search on the other monitor", "other"),
    ("switch back", "other"), ("click Play on the TV", "external"), ("switch to the TV", "external"),
    ("switch to built-in screen", "built-in"), ("open the menu on my laptop screen", "built-in"),
    ("look at the HDMI monitor", "hdmi"), ("change monitor", "other"),
    ("Click the Search button", ""), ("click the blue link on this screen", ""), ("what's on the screen?", ""),
    ("click Display settings", ""), ("click TV Shows", ""), ("click the next button on the screen", ""),
    ("click Screenshots", ""), ("switch to Chrome", ""), ("scroll down", ""), ("switch to the other tab", ""),
])
def test_requested_monitor(request_, target):
    assert requested_monitor(request_) == target


@pytest.fixture
def engine(real_actions, set_live, monkeypatch):
    set_live("false")
    op = MagicMock()
    op.return_value.input.dry_run = True
    monkeypatch.setattr(agent_daemon, "ThreeSpeedOperator", op)
    monkeypatch.setattr(agent_daemon, "LocalVoiceTTS", MagicMock())
    monkeypatch.setattr(agent_daemon, "get_window_context_line", lambda: "")
    monkeypatch.setattr(agent_daemon, "get_outputs", lambda: ["HDMI-A-1", "eDP-1"])
    monkeypatch.setattr(agent_daemon, "switch_monitor", MagicMock(return_value={"ok": True, "watching": "eDP-1"}))
    eng = agent_daemon.WarmAgentEngine()
    eng.seen = []

    def script(*replies):
        left = eng.left = list(replies)

        def ask(*_a):
            eng.seen.append(json.loads(json.dumps(eng.messages)))
            r = left.pop(0)
            if isinstance(r, tuple):
                return {"role": "assistant", "tool_calls": [{"id": str(len(eng.seen)), "function": {"name": r[0], "arguments": json.dumps(r[1])}}]}
            return {"role": "assistant", "content": r}

        eng._ask_llm = ask

    eng.script = script
    return eng


SWITCH = ("switch_monitor", {"monitor": "other"})
SCROLL = ("launch_app", {"query": "steam"})  # any action that a dry run simulates


@pytest.mark.parametrize("reply", ["I clicked Search.", "I can't see it. Should I check the other screen?"])
def test_unasked_switch_is_refused_and_asked_about(engine, reply):
    engine.script(SWITCH, SWITCH, reply)
    assert engine.run_goal("Click the Search button", False)["final"] == QUESTION
    agent_daemon.switch_monitor.assert_not_called()


def test_yes_switches_once_and_carries_out_the_first_request(engine):
    engine.script(SWITCH, "I can't find it.")
    engine.run_goal("Click the Search button", False)
    engine.script(SWITCH, SCROLL, "ok")
    res = engine.run_goal("yes", False)
    agent_daemon.switch_monitor.assert_called_once_with("other")  # a second "other" would switch back
    assert res["final"].startswith("Dry run: I would open steam.")
    assert engine.seen[-3][-1]["content"].endswith("User request: Click the Search button")
    assert QUESTION not in json.dumps(engine.messages)


@pytest.mark.parametrize("answer", ["no", "never mind"])
def test_no_stays_on_this_screen(engine, answer):
    engine.script(SWITCH, "I can't find it.")
    engine.run_goal("Click the Search button", False)
    assert engine.run_goal(answer, False)["final"] == action_check.LEFT_ALONE
    assert engine.run_goal("yes", False)["final"] == action_check.NOT_ASKED
    agent_daemon.switch_monitor.assert_not_called()


def test_failed_switch_is_told(engine):
    engine.script(SWITCH, "I can't find it.")
    engine.run_goal("Click the Search button", False)
    agent_daemon.switch_monitor.return_value = {"ok": False, "error": "eDP-1 is not shared."}
    assert engine.run_goal("yes", False)["final"] == "That did not work. eDP-1 is not shared."


def test_found_on_this_screen_after_all(engine):
    engine.script(SWITCH, SCROLL, "Done.")
    assert engine.run_goal("start steam for me", False)["final"] == "Dry run: I would open steam."


def test_a_question_about_the_screen_is_still_answered(engine):
    engine.script(SWITCH, "This page is about cats.")
    assert engine.run_goal("what is this page about?", False)["final"] == "This page is about cats."
    agent_daemon.switch_monitor.assert_not_called()


def test_the_named_screen_wins_over_the_models_choice(engine):
    engine.script(("switch_monitor", {"monitor": "built-in"}), "Now watching the TV.")
    engine.run_goal("switch to the TV", False)
    agent_daemon.switch_monitor.assert_called_once_with("external")


def test_the_models_own_offer_becomes_the_built_in_question(engine):
    engine.script("I don't see a gift card button here. Would you like me to check the other screen?")
    assert engine.run_goal("start the gift card thing for me please", False)["final"] == QUESTION
    engine.script(SCROLL, "ok")
    assert engine.run_goal("yes", False)["final"].startswith("Dry run: I would open steam.")
    agent_daemon.switch_monitor.assert_called_once_with("other")


def test_question_after_a_simulated_step_still_counts(engine):
    engine.script(SCROLL, SWITCH, "I can't find it.")
    res = engine.run_goal("Click the checkout button", False)["final"]
    assert res.startswith("Dry run: I would open steam.") and res.endswith(QUESTION)
    assert engine.run_goal("no", False)["final"] == action_check.LEFT_ALONE
    assert [m["role"] for m in engine.messages] == ["system"]


@pytest.mark.parametrize("request_,target", [("Switch to the built-in screen.", "built-in"), ("switch screens", "other"), ("switch to the TV", "external"), ("switch back", "other")])
def test_plain_switch_needs_no_model(engine, request_, target):
    engine.script()
    assert engine.run_goal(request_, False)["final"] == "Now watching eDP-1."
    agent_daemon.switch_monitor.assert_called_once_with(target)


def test_guard_is_off_with_one_monitor(engine, monkeypatch):
    monkeypatch.setattr(agent_daemon, "get_outputs", lambda: ["eDP-1"])
    engine.script(SWITCH, "There is only one.")
    engine.run_goal("Click the Search button", False)
    agent_daemon.switch_monitor.assert_called_once()
    assert screen_guard.REFUSED not in json.dumps(engine.messages)
