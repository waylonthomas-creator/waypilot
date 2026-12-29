"""Waypilot must not claim an action that no tool call made."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from waypilot import action_check, agent_daemon, control_bus
from waypilot.agent_daemon import DAEMON_TOOLS_SCHEMA
from waypilot.close_guard import CloseGuard, front_window_keys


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
    monkeypatch.setattr(agent_daemon.WarmAgentEngine, "_quick_command", lambda *_a: None)  # these tests are about the model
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
    assert [m["role"] for m in engine.seen[-2]] == ["system", "user"]  # afresh, without the earlier answer
    assert res["final"] == engine.messages[-1]["content"] == "Dry run: I would set the brightness to 60 percent."
    assert len(engine.messages) == 5


def test_claim_without_action_is_never_shown(engine):
    engine.script("Scrolled down.", "I scrolled down.")
    assert engine.run_goal("scroll down", False)["final"] == action_check.NOT_DONE
    assert [m["role"] for m in engine.messages] == ["system"]  # nothing left to copy


def test_follow_up_keeps_its_context_and_gets_a_reminder(engine):
    engine.script(SET_60, "Would set it to 60.")
    engine.run_goal("Set brightness to 60%.", False)
    engine.script("Would set it to 70.", {"tool": "set_level", "args": {"setting": "brightness", "change": 10}}, "Would set it to 70.")
    engine.run_goal("a bit more", False)
    assert "[Check]" in engine.seen[-2][-1]["content"] and "would_set" in json.dumps(engine.seen[-2])
    assert "[Check]" not in json.dumps(engine.messages)


def test_commands_work_again_after_a_vague_exchange(engine):
    """Seen on the real machine: every later command was answered with "I did not do that"."""
    engine.script("Which thing?")
    engine.run_goal("open the thing", False)
    engine.run_goal("never mind", False)
    assert [m["role"] for m in engine.messages] == ["system"]
    engine.messages.append({"role": "assistant", "content": action_check.NOT_DONE})
    engine.script(action_check.NOT_DONE, SET_60, "Done — it would be 60 percent.")
    res = engine.run_goal("Set brightness to 60%", False)
    assert res["final"] == "Dry run: I would set the brightness to 60 percent."
    assert action_check.NOT_DONE not in json.dumps(engine.messages)


@pytest.mark.parametrize("request_,dropped", [
    ("Never mind.", True), ("no, forget it", True), ("cancel", True), ("nothing", True),
    ("never mind that, open Dolphin and Chrome", False), ("cancel the download in Chrome", False), ("open Dolphin", False),
])
def test_never_mind(request_, dropped):
    assert action_check.is_never_mind(request_) is dropped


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
    engine._was_action = True
    ask = engine._ask_llm

    def ask_until_late(*a):
        if not engine.left:
            raise agent_daemon.OutOfTime
        return ask(*a)

    engine._ask_llm = ask_until_late
    assert engine.run_goal("scroll down more", False)["ok"] is False
    assert "[Check]" not in json.dumps(engine.messages)


def test_refused_level_always_ends_in_waypilots_own_question(engine):
    call = {"tool": "set_level", "args": {"setting": "volume", "percent": 60}}
    engine.script(call, "I would set the volume to 60 percent.")
    res = engine.run_goal("Separateness to 60 percent", False)
    asked = "Nothing was changed. Did you mean the screen brightness or the sound volume?"
    assert res["final"] == engine.messages[-1]["content"] == asked
    assert f"FINAL: {asked}" in res["log"]
    engine.script(SET_60, "I would set it to 60.")  # "the brightness" now answers that question
    res = engine.run_goal("the brightness", False)
    assert res["final"] == "Dry run: I would set the brightness to 60 percent."
    assert f"FINAL: {res['final']}" in res["log"]


def test_large_rise_asks_with_the_numbers(engine, monkeypatch):
    monkeypatch.setattr(agent_daemon, "get_volume", lambda: (40, False))
    engine.script({"tool": "set_level", "args": {"setting": "volume", "percent": 90}}, "Volume set to 90.")
    res = engine.run_goal("volume to 90", False, from_voice=True)
    assert res["final"] == "Nothing was changed. Shall I raise the volume from 40 to 90 percent?"


REFUSED = json.dumps({"error": "Nothing was typed: the active window is 'kate'. Call focus_window first."})
OK = json.dumps({"ok": True})


@pytest.mark.parametrize("results,reply,shown", [
    ([("paste_text", REFUSED)], "Typed hello.", "That did not work. Nothing was typed: the active window is 'kate'."),
    ([("paste_text", REFUSED), ("focus_window", OK)], "Typed hello.", "That did not work. Nothing was typed: the active window is 'kate'."),
    ([("paste_text", REFUSED), ("focus_window", OK), ("type_text", OK)], "Typed hello.", "Typed hello."),
    ([("paste_text", REFUSED)], "I could not type it.", "I could not type it."),
    ([("launch_app", '{"ok": false, "error": "No app"}'), ("focus_window", OK)], "Kate is open.", "Kate is open."),
    ([("launch_app", '{"ok": false, "error": "No app matches."}')], "Opened Foo.", "That did not work. No app matches."),
    ([("list_windows", "[]"), ("browser_read_page", '{"ok": false, "error": "x"}')], "All fine.", "All fine."),
])
def test_hidden_failures_are_told(results, reply, shown):
    failures = action_check.Failures()
    for tool, result in results:
        failures.add_result(tool, result)
    assert failures.correct(reply) == shown


@pytest.mark.parametrize("request_,note", [
    ("open the thing", action_check.UNCLEAR_NOTE), ("open Dolphin", action_check.ACTION_NOTE),
    ("Battery level", action_check.LIVE_VALUE_NOTE), ("what is the time", ""),
    ("how much disk space is left?", action_check.LIVE_VALUE_NOTE),
])
def test_notes(request_, note):
    assert action_check.note_for(request_, action_check.asks_for_action(request_)) == note


def test_real_steps_in_a_dry_run_are_not_denied(engine, monkeypatch):
    monkeypatch.setattr(agent_daemon, "switch_monitor", lambda _m: {"ok": True, "watching": "eDP-1"})
    switch = {"tool": "switch_monitor", "args": {"monitor": "other"}}
    engine.script(switch, "Now watching eDP-1.")
    assert engine.run_goal("switch screens", False)["final"] == "Now watching eDP-1."
    engine.script(switch, SET_60, "Switched, and would dim.")
    assert engine.run_goal("switch screens and set brightness to 60", False)["final"] == (
        "Dry run: I would set the brightness to 60 percent. Switched, and would dim.")


def test_vague_request_ends_in_a_question(engine, monkeypatch):
    engine.script(SET_60, "ok")
    engine.run_goal("Set brightness to 60%", False)
    monkeypatch.setattr(agent_daemon, "list_windows", lambda: [])
    engine.script({"tool": "list_windows", "args": {}}, "I would open the Files app.")
    assert engine.run_goal("open the thing", False)["final"] == action_check.WHICH_ONE
    assert action_check.UNCLEAR_NOTE in json.dumps(engine.seen[-1][-3]) and engine.left == []
    engine.script({"tool": "launch_app", "args": {"query": "dolphin"}}, "I have opened Dolphin.")
    assert engine.run_goal("Dolphin", False)["final"] == "Dry run: I would open dolphin."


CLAUDE = {"cls": "claude-desktop", "caption": "Claude", "id": "{1}"}
DOLPHIN = {"cls": "org.kde.dolphin", "caption": "Downloads", "id": "{2}"}
ALT_F4 = {"tool": "hold_key", "args": {"key": "alt+f4"}}


@pytest.fixture
def front(engine, monkeypatch):
    window = dict(CLAUDE)
    monkeypatch.setattr(agent_daemon, "get_active_window", lambda: window)
    engine.op.input.hold_key.side_effect = lambda key, **_k: SimpleNamespace(action="hold_key", params={"key": key}, dry_run=True)
    engine.op.verify_visual_change.return_value = {}
    engine.op.capturer._try_pipewire_shm.return_value = None
    engine.op.last_image = None
    return window


ASKED = 'Nothing was closed. The window in front is Claude Desktop, "Claude". Shall I close it?'


def test_closing_an_unnamed_window_is_asked_first(engine, front):
    engine.script()  # the model is not needed at any point
    assert engine.run_goal("Close this window", False, from_voice=True)["final"] == ASKED
    engine.op.input.hold_key.assert_not_called()
    assert engine.run_goal("Yes, close it.", False)["final"] == "Dry run: I would press alt+f4."
    engine.op.input.hold_key.assert_called_once()  # one yes closes one window
    assert engine.run_goal("yes", False)["final"] == action_check.NOT_ASKED
    engine.op.input.hold_key.assert_called_once()
    assert [m["role"] for m in engine.messages] == ["system"]


def test_the_model_cannot_close_an_unnamed_window(engine, front):
    engine.script(ALT_F4, "I closed the window.")
    assert engine.run_goal("I am finished with this", False)["final"] == ASKED
    engine.op.input.hold_key.assert_not_called()


@pytest.mark.parametrize("answer,then,final", [
    ("no", CLAUDE, action_check.LEFT_ALONE), ("No.", DOLPHIN, action_check.LEFT_ALONE), ("never mind", CLAUDE, action_check.LEFT_ALONE),
    ("yes", DOLPHIN, 'Nothing was closed. The window in front is Dolphin, "Downloads". Shall I close it?'),
    ("close this window", CLAUDE, ASKED),
])
def test_a_yes_counts_only_for_the_window_that_was_named(engine, front, answer, then, final):
    engine.script()
    engine.run_goal("Close this window", False)
    front.update(then)
    assert engine.run_goal(answer, False)["final"] == final
    engine.op.input.hold_key.assert_not_called()


def test_a_yes_does_not_carry_over_from_dry_run_to_live(engine, front, set_live):
    engine.script()
    engine.run_goal("Close this window", False)
    set_live("true")
    assert engine.run_goal("yes", True)["final"] == action_check.NOT_ASKED
    engine.op.input.hold_key.assert_not_called()


def test_stray_yes_and_no_never_reach_the_model(engine):
    engine.script()
    for text, final in [("Yes.", action_check.NOT_ASKED), ("No.", action_check.LEFT_ALONE), ("okay", action_check.NOT_ASKED)]:
        assert engine.run_goal(text, False)["final"] == final


def test_no_to_the_models_own_question_goes_to_the_model(engine):
    engine.script("Should I leave Chrome open?")
    engine.run_goal("tidy my desktop", False)
    engine.script("Then I will need its name.")
    assert engine.run_goal("no", False)["final"] == "Then I will need its name."


@pytest.mark.parametrize("request_,keys", [
    ("Close this window", "alt+f4"), ("please close the current tab.", "ctrl+w"), ("Close it", "alt+f4"), ("quit", "alt+f4"),
    ("close Dolphin", ""), ("close the window on the left", ""), ("close this window and open Dolphin", ""), ("what is close", ""),
])
def test_front_window_requests(request_, keys):
    assert front_window_keys(request_) == keys


@pytest.mark.parametrize("request_,window,keys,asks", [
    ("close Dolphin", DOLPHIN, ["alt+f4"], False), ("close the files window", DOLPHIN, ["Alt+F4"], False),
    ("close Dolphin", CLAUDE, ["alt+f4"], True), ("close the tab", CLAUDE, ["ctrl+w"], True),
    ("close the window", DOLPHIN, ["control+q"], True), ("close Dolphin", DOLPHIN, ["alt+f4", "alt+f4"], True),
    ("open a new tab in Dolphin", DOLPHIN, ["ctrl+w"], True),
    ("close this", {"cls": "", "caption": ""}, ["alt+f4"], True), ("go to the address bar", CLAUDE, ["ctrl+l"], False),
])
def test_close_guard(request_, window, keys, asks):
    guard = CloseGuard()
    guard.new_request(request_)
    assert (guard.refusal(keys, lambda: window) is not None) is asks


def test_reflex_steps_cannot_close_a_window_either(engine, front):
    engine.script({"tool": "run_reflex_procedure", "args": {"steps": [{"op": "hold_key", "key": "alt+f4"}]}}, "Closed.")
    assert engine.run_goal("I am finished with this", False)["final"] == ASKED
    engine.op.run_reflex_procedure.assert_not_called()


@pytest.mark.parametrize("request_,reply,looked,claims", [
    ("Separateness to 60 percent", "I'd set the volume to 60 percent.", False, True),
    ("the brightness", "I would set the brightness to 60 percent.", False, True), ("hm", "Done.", False, True),
    ("hm", "I’ve opened Dolphin.", False, True), ("hm", "I'll open Dolphin.", True, True),
    ("find my downloads", "I've found three files.", True, False), ("hello", "I'd be happy to help.", False, False),
    ("what did you do?", "I've set the brightness to 60 percent.", False, False), ("hm", "I have no tool for that.", False, False),
    ("hm", "I would not do that.", False, False), ("Battery level", "It is at 85 percent.", True, False),
])
def test_claims(request_, reply, looked, claims):
    assert action_check.claims_action(request_, reply, looked) is claims


def test_claim_after_an_unclear_request_is_checked(engine):
    call = {"tool": "set_level", "args": {"setting": "volume", "percent": 60}}
    engine.script("I'd set the volume to 60 percent.", call, "I'd set the volume to 60 percent.")
    assert "Did you mean the screen brightness" in engine.run_goal("Separateness to 60 percent", False)["final"]
    assert engine.left == []
    engine.script("I'd do this.", "I'd do this.")
    assert engine.run_goal("Separateness to 60 percent", False)["final"] == action_check.NOT_DONE
    engine.script("I'd do this.", "Which setting do you mean?")
    assert engine.run_goal("Separateness to 60 percent", False)["final"] == "Which setting do you mean?"


def test_yes_to_closing_is_blocked_by_emergency_stop(engine, front, set_live):
    set_live("true")
    engine.script()
    assert engine.run_goal("Close this window", True)["final"] == ASKED
    control_bus.set_emergency_stop(True, "test")
    res = engine.run_goal("yes", True)
    assert res["ok"] is False and "Emergency Stop is active" in res["final"]
    engine.op.input.hold_key.assert_not_called()
    control_bus.set_emergency_stop(False, "test")
    assert engine.run_goal("yes", True)["final"] == action_check.NOT_ASKED
    engine.op.input.hold_key.assert_not_called()


@pytest.mark.parametrize("boundary", ["reset", "cancel", "stop_resume"])
def test_confirmation_cannot_survive_a_boundary(engine, front, boundary):
    engine.script()
    assert engine.run_goal("Close this window", False)["final"] == ASKED
    if boundary == "reset":
        engine.reset_memory()
    elif boundary == "cancel":
        engine.cancel()
    else:
        control_bus.set_emergency_stop(True)
        control_bus.set_emergency_stop(False)  # no request reached agentd during the stop
    assert engine.run_goal("yes", False)["final"] == action_check.NOT_ASKED
    engine.op.input.hold_key.assert_not_called()


def test_changed_tab_needs_a_new_yes_in_the_same_window(engine, front):
    engine.script()
    front.update(cls="google-chrome", caption="Inbox")
    assert "Inbox" in engine.run_goal("Close this tab", False)["final"]
    front.update(caption="Draft")
    assert "Draft" in engine.run_goal("yes", False)["final"]
    engine.op.input.hold_key.assert_not_called()
    engine.run_goal("yes", False)
    engine.op.input.hold_key.assert_called_once()
