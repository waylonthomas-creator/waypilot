"""Exact commands run without the model, through the same checks as the model's own calls."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from waypilot import agent_daemon, control_bus, quick_commands
from waypilot.desktop_ops import APP_ALIASES


@pytest.mark.parametrize("request_,want", [
    ("Set brightness to 60%.", ("brightness", "percent", 60)), ("Set the brightness to 50 percent", ("brightness", "percent", 50)),
    ("Turn volume down to 12.", ("volume", "percent", 12)), ("Turn the volume down by 10.", ("volume", "change", -10)),
    ("volume up by 10", ("volume", "change", 10)), ("Volume 40", ("volume", "percent", 40)),
    ("turn up the volume", ("volume", "change", 10)), ("Please lower the brightness by twenty percent", ("brightness", "change", -20)),
    ("raise the volume to 30", ("volume", "percent", 30)), ("set the volume to fifty", ("volume", "percent", 50)),
])
def test_levels(request_, want):
    setting, kind, value = want
    assert quick_commands.parse_level(request_) == {"setting": setting, kind: value}


@pytest.mark.parametrize("request_", [
    "Separateness to 60 percent", "set it to 50", "a bit more", "set the volume", "set volume to 150",
    "set the brightness to 60 percent on the TV", "set volume to 40 and open Dolphin", "don't set the volume to 40",
    "what is the volume", "set the brightness to 60 or 70", "volume", "set the volume and brightness to 50",
])
def test_everything_else_goes_to_the_model(request_):
    assert quick_commands.parse_level(request_) is None
    assert quick_commands.app_call(request_, APP_ALIASES, lambda: [], lambda: []) is None


ENTRIES = [{"id": "org.kde.kate", "name": "Kate"}, {"id": "a.notes", "name": "Notes"}, {"id": "b.notes", "name": "Notes"}]
OPEN = [{"cls": "org.kde.konsole", "caption": "~"}, {"cls": "google-chrome", "caption": "Dolphin facts"}]


@pytest.mark.parametrize("request_,call", [
    ("Open Dolphin.", ("launch_app", "dolphin")), ("open Konsole", ("focus_window", "konsole")), ("Open Kate", ("launch_app", "kate")),
    ("switch to Chrome", ("focus_window", "chrome")), ("Can you open the terminal?", None), ("open the terminal", ("focus_window", "terminal")),
    ("switch to Dolphin", None), ("open Notes", None), ("open the thing", None), ("open a new Konsole window", None),
    ("open Dolphin and Chrome", None), ("open browser", None), ("open Downloads", None), ("open youtube.com", None),
])
def test_apps(request_, call):
    got = quick_commands.app_call(request_, APP_ALIASES, lambda: ENTRIES, lambda: OPEN)
    assert got == (call and (call[0], {"query": call[1]}))


@pytest.fixture
def engine(real_actions, set_live, monkeypatch):
    set_live("true")
    op = MagicMock()
    op.return_value.input.dry_run = False
    monkeypatch.setattr(agent_daemon, "ThreeSpeedOperator", op)
    monkeypatch.setattr(agent_daemon, "LocalVoiceTTS", MagicMock())
    monkeypatch.setattr(agent_daemon, "get_window_context_line", lambda: "")
    monkeypatch.setattr(agent_daemon, "get_volume", lambda: (40, False))
    monkeypatch.setattr(agent_daemon, "list_windows", lambda: OPEN)
    monkeypatch.setattr(agent_daemon, "set_level", MagicMock(side_effect=lambda setting, percent, change, monitor: {
        "ok": True, "was_percent": 40, "report": f"{setting.title()} 40 to {percent if percent is not None else 40 + change} percent."}))
    monkeypatch.setattr(agent_daemon, "focus_window", MagicMock(return_value={"ok": True}))
    eng = agent_daemon.WarmAgentEngine()
    eng._ask_llm = MagicMock(side_effect=AssertionError("asked the model"))
    return eng


def test_level_runs_without_the_model(engine):
    assert engine.run_goal("Volume up by 10", True, from_voice=True)["final"] == "Volume 40 to 50 percent."
    assert engine.run_goal("open Konsole", True)["final"] == "Switched to Konsole."
    roles = [m["role"] for m in engine.messages]
    assert roles == ["system"] + ["user", "assistant", "tool", "assistant"] * 2


def test_follow_up_goes_to_the_model_with_its_context(engine):
    engine.run_goal("volume 40", True)
    call = {"id": "1", "function": {"name": "set_level", "arguments": json.dumps({"setting": "volume", "change": 5})}}
    engine._ask_llm = MagicMock(side_effect=[{"role": "assistant", "tool_calls": [call]}, {"role": "assistant", "content": "ok"}])
    assert engine.run_goal("a bit more", True)["final"] == "Volume 40 to 45 percent."


def test_large_rise_is_still_asked_and_yes_is_quick(engine):
    asked = "Nothing was changed. Shall I raise the volume from 40 to 90 percent?"
    assert engine.run_goal("set the volume to 90", True, from_voice=True)["final"] == asked
    assert engine.run_goal("no", True, from_voice=True)["final"] == "Okay, nothing was done."
    agent_daemon.set_level.assert_not_called()
    assert engine.run_goal("set the volume to 90", True, from_voice=True)["final"] == asked
    assert engine.run_goal("Yes.", True, from_voice=True)["final"] == "Volume 40 to 90 percent."


def test_dry_run_and_emergency_stop_hold(engine, set_live):
    control_bus.set_emergency_stop(True, "test")
    assert "Emergency Stop" in engine.run_goal("volume 30", True)["final"]
    control_bus.set_emergency_stop(False, "test")
    set_live("false")
    assert engine.run_goal("volume 30", True)["final"] == "Dry run: I would set the volume to 30 percent."
    assert engine.run_goal("open Konsole", True)["final"] == "Dry run: I would switch to konsole."
    agent_daemon.set_level.assert_not_called()
    agent_daemon.focus_window.assert_not_called()


def test_failed_app_is_left_to_the_model(engine):
    agent_daemon.focus_window.return_value = {"ok": False, "error": "No open window matches"}
    engine._ask_llm = MagicMock(return_value={"role": "assistant", "content": "Which window do you mean?"})
    assert engine.run_goal("switch to Konsole", True)["final"] == "Which window do you mean?"


def test_remembered_names_are_left_to_the_model(engine, monkeypatch):
    monkeypatch.setattr(agent_daemon, "format_memory_context", lambda: "[User Memory] terminal=kitty")
    engine._ask_llm = MagicMock(return_value={"role": "assistant", "content": "Which window do you mean?"})
    engine.run_goal("open the terminal", True)
    engine._ask_llm.assert_called()


@pytest.mark.parametrize("boundary", ["reset", "mode", "cancel"])
def test_stale_numeric_correction_cannot_adjust_mixer(engine, boundary):
    engine.run_goal("set volume to 30", boundary != "mode")
    agent_daemon.set_level.reset_mock()
    if boundary == "reset":
        engine.reset_memory()
    elif boundary == "cancel":
        engine.cancel()
    result = engine.run_goal("no, I meant 40", True)
    assert result["ok"] and "full command" in result["final"]
    agent_daemon.set_level.assert_not_called()
    engine._ask_llm.assert_not_called()


def test_reset_invalidates_spoken_volume_confirmation(engine):
    assert "Shall I" in engine.run_goal("set the volume to 90", True, from_voice=True)["final"]
    engine.reset_memory()
    engine.run_goal("yes", True, from_voice=True)
    agent_daemon.set_level.assert_not_called()
