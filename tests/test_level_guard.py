"""Misheard words must not change the volume or the brightness."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from waypilot import agent_daemon, desktop_ops
from waypilot.level_guard import LevelGuard


def allowed(guard, request, setting, percent=None, change=None, now=40, spoken=True):
    guard.new_request(request, spoken)
    if guard.refusal(setting, percent, change, lambda: now) is not None:
        return False
    guard.record(setting, now)
    return True


@pytest.mark.parametrize("request_,setting,ok", [
    ("Separateness to 60%.", "volume", False), ("Separateness to 60%.", "brightness", False),
    ("Set Brightness to 60%.", "brightness", True), ("Set Brightness to 60%.", "volume", False),
    ("Turn volume down to 12.", "volume", True), ("Make it louder", "volume", True),
    ("Dim the TV", "brightness", True), ("turn the screen down", "brightness", True),
    ("turn down the sound on the other screen", "volume", True),
    ("turn down the sound on the other screen", "brightness", False),
    ("turn it up", "volume", False), ("60%", "volume", False),
])
def test_the_request_must_name_the_setting(request_, setting, ok):
    assert allowed(LevelGuard(), request_, setting, percent=60) is ok


@pytest.mark.parametrize("request_,ok", [
    ("a bit more", True), ("Back up to 50 percent.", True), ("Separateness to 60%.", False), ("open Dolphin", False),
])
def test_follow_ups_continue_only_the_previous_change(request_, ok):
    guard = LevelGuard()
    assert allowed(guard, "volume 40", "volume", percent=40)
    assert allowed(guard, request_, "brightness", change=5) is False
    guard = LevelGuard()
    assert allowed(guard, "volume 40", "volume", percent=40)
    assert allowed(guard, request_, "volume", change=5) is ok


def test_follow_up_ends_with_another_command():
    guard = LevelGuard()
    assert allowed(guard, "volume 40", "volume", percent=40)
    guard.new_request("open Dolphin", True)
    assert not allowed(guard, "a bit more", "volume", change=5)


def test_large_spoken_rise_needs_a_yes():
    guard = LevelGuard()
    assert not allowed(guard, "volume to 80", "volume", percent=80)
    assert guard.refusal("volume", 80, None, lambda: 40)  # the model tries again by itself
    assert not allowed(guard, "no", "volume", percent=80)
    assert not allowed(guard, "volume to 80", "volume", percent=80)
    assert not allowed(guard, "yes", "volume", percent=100)  # more than was asked, so it is asked again
    assert allowed(guard, "Yes, do it.", "volume", percent=80)
    assert allowed(LevelGuard(), "volume to 65", "volume", percent=65)
    assert allowed(LevelGuard(), "volume to 5", "volume", percent=5)
    assert allowed(LevelGuard(), "volume to 100", "volume", percent=100, spoken=False)


def test_small_steps_do_not_add_up_to_a_large_rise():
    guard = LevelGuard()
    assert allowed(guard, "louder", "volume", change=20, now=40)
    assert guard.refusal("volume", None, 20, lambda: 60)


def test_a_mistake_can_be_put_back():
    guard = LevelGuard()
    assert allowed(guard, "Turn volume down to 12.", "volume", percent=12, now=60)
    assert allowed(guard, "No, I said something else", "volume", percent=60, now=12)


@pytest.fixture
def engine(real_actions, set_live, monkeypatch):
    set_live("true")
    monkeypatch.setattr(agent_daemon, "ThreeSpeedOperator", MagicMock())
    monkeypatch.setattr(agent_daemon, "LocalVoiceTTS", MagicMock())
    monkeypatch.setattr(agent_daemon, "get_window_context_line", lambda: "")
    monkeypatch.setattr(agent_daemon, "get_volume", lambda: (40, False))
    monkeypatch.setattr(agent_daemon, "set_level", MagicMock(return_value={
        "ok": True, "volume_percent": 60, "was_percent": 40, "report": "Volume 40 to 60 percent."}))
    eng = agent_daemon.WarmAgentEngine()

    def model(percent):
        call = {"id": "1", "function": {"name": "set_level", "arguments": json.dumps({"setting": "volume", "percent": percent})}}
        replies = iter([{"role": "assistant", "tool_calls": [call]}, {"role": "assistant", "content": "Did you mean the volume?"}])
        eng._ask_llm = lambda *_a: next(replies)

    eng.model = model
    return eng


def test_reply_gives_the_old_and_new_value(engine):
    engine.model(60)
    assert engine.run_goal("volume to 60", True, from_voice=True)["final"] == "Volume 40 to 60 percent."


def test_misheard_request_changes_nothing(engine):
    engine.model(60)
    res = engine.run_goal("Separateness to 60%.", True, from_voice=True)
    agent_daemon.set_level.assert_not_called()
    assert res["final"] == "Nothing was changed. Did you mean the screen brightness or the sound volume?"


def test_volume_reports_old_and_new_value(set_live, monkeypatch):
    set_live("true")
    level = [40]

    def wpctl(cmd, **_k):
        if cmd[1] == "set-volume":
            level[0] = int(cmd[-1].rstrip("%"))
        return SimpleNamespace(returncode=0, stdout=f"Volume: {level[0] / 100:.2f}\n", stderr="")

    monkeypatch.setattr(desktop_ops.subprocess, "run", wpctl)
    assert desktop_ops.set_level("volume", percent=12)["report"] == "Volume 40 to 12 percent."
