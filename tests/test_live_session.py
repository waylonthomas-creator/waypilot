"""Problems from the owner's first own session: monitors, stalls, quiet errors, typing blind."""
from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

import pytest

from waypilot import agent_daemon, control_bus, desktop_ops, monitors, screen_layout
from waypilot.reflex_engine import check_reflex_steps
from waypilot.screen_layout import Output

HDMI = Output("HDMI-A-1", 0, 0, 2560, 1440, 1.5)
BUILTIN = Output("eDP-1", 2560, 165, 1463, 914, 1.75)


# --- switching monitors -------------------------------------------------------------


@pytest.mark.parametrize("said,want", [
    ("other", BUILTIN), ("the other screen", BUILTIN), ("tablet", BUILTIN), ("built-in", BUILTIN), ("eDP-1", BUILTIN),
    ("HDMI", HDMI), ("external monitor", HDMI), ("banana", None),
])
def test_match_monitor(said, want):
    assert monitors.match_monitor(said, [HDMI, BUILTIN], HDMI) == want


@pytest.fixture
def desk(monkeypatch, tmp_path):
    monkeypatch.setattr(monitors, "get_outputs", lambda max_age_s=0: [HDMI, BUILTIN])
    monkeypatch.setattr(monitors, "CHOICE_PATH", tmp_path / "choice.json")
    monkeypatch.setattr(monitors, "TOKEN_FILE", tmp_path / "token")
    monkeypatch.setattr(monitors, "subprocess", MagicMock())
    monitors.TOKEN_FILE.write_text("old")

    def capture(**meta):
        screen_layout.FRAME_META.write_text(json.dumps({"width": 3840, "height": 2160, "monitor": "HDMI-A-1", **meta}))

    capture(monitors=["HDMI-A-1", "eDP-1"])
    return capture


def test_switch_to_a_shared_monitor(desk, monkeypatch):
    real_choose = monitors._choose

    def choose(name):
        real_choose(name)
        desk(monitors=["HDMI-A-1", "eDP-1"], monitor=name)  # what the capture daemon does

    monkeypatch.setattr(monitors, "_choose", choose)
    assert monitors.switch_monitor("other")["watching"] == "eDP-1"
    monitors.subprocess.Popen.assert_not_called()


def test_unshared_monitor_asks_the_user_and_keeps_the_old_choice(desk):
    desk(monitors=["HDMI-A-1"])
    res = monitors.switch_monitor("tablet")
    assert res["ok"] is False and res["needs_user"] and "KDE is asking" in res["error"]
    monitors.subprocess.Popen.assert_called_once()
    assert monitors.TOKEN_FILE.with_suffix(".bak").read_text() == "old"


def test_switch_that_does_not_happen_is_not_claimed(desk):
    assert monitors.switch_monitor("other", timeout_s=0.1)["ok"] is False


# --- assistant: time, thinking, errors --------------------------------------------------


def reply(status=200, finish="stop", **msg):
    r = MagicMock(status_code=status, text="")
    r.json.return_value = {"choices": [{"finish_reason": finish, "message": {"role": "assistant", **msg}}]}
    return r


@pytest.fixture
def engine(real_actions, set_live, monkeypatch):
    set_live("true")
    op = MagicMock()
    op.input.dry_run = False
    monkeypatch.setattr(agent_daemon, "ThreeSpeedOperator", lambda **_k: op)
    monkeypatch.setattr(agent_daemon, "LocalVoiceTTS", MagicMock())
    monkeypatch.setattr(agent_daemon, "get_window_context_line", lambda: "")
    eng = agent_daemon.WarmAgentEngine()
    eng.cfg.voice.tts_on_voice = True
    eng.http = MagicMock()
    return eng


def sent(engine, i):
    return engine.http.post.call_args_list[i].kwargs["json"]


def test_long_thinking_is_off_unless_the_server_refuses_the_setting(engine):
    engine.http.post.side_effect = [reply(400), reply(content="Hi"), reply(content="Hi")]
    assert engine.run_goal("a", execute=True)["ok"]
    assert engine.run_goal("b", execute=True)["ok"]
    assert sent(engine, 0)["chat_template_kwargs"] == {"enable_thinking": False}
    assert "chat_template_kwargs" not in sent(engine, 1) and "chat_template_kwargs" not in sent(engine, 2)


def test_reply_cut_off_while_thinking_is_explained_and_spoken(engine):
    engine.http.post.side_effect = [reply(finish="length", content="", reasoning_content="hmm")]
    res = engine.run_goal("a", execute=True, from_voice=True)
    assert res["ok"] is False and "thought for too long" in res["final"]
    engine.tts.speak_async.assert_called_once()
    toast = control_bus.read_overlay()["toast"]
    assert toast["expires_at"] - time.time() > 12


def test_command_ends_when_time_is_up(engine):
    engine.cfg.llm.max_seconds = 0.2
    engine.http.post.side_effect = lambda *_a, **_k: time.sleep(0.8)
    t0 = time.monotonic()
    res = engine.run_goal("a", execute=True, from_voice=True)
    assert res["ok"] is False and "took longer" in res["final"]
    assert time.monotonic() - t0 < 2
    assert engine.messages[-1]["role"] == "assistant"
    engine.tts.speak_async.assert_called_once()


# --- typing goes only into the intended window ---------------------------------------------


@pytest.mark.parametrize("args,why", [
    ({"text": "x", "window": "konsole"}, "Steam ('Library') is in front, not Konsole"),
    ({"text": "x"}, "Name the window"),
])
@pytest.mark.parametrize("tool", ["paste_text", "type_text"])
def test_typing_into_the_wrong_window_is_refused(engine, tool, args, why):
    res = json.loads(engine._dispatch(tool, args)[0])
    assert why in res["error"]
    engine.op.input.paste_text.assert_not_called()
    engine.op.input.type_text.assert_not_called()


def test_unknown_active_window_is_refused(monkeypatch):
    monkeypatch.setattr(desktop_ops, "get_active_window", lambda: {"caption": "", "cls": ""})
    assert "Could not tell" in desktop_ops.wrong_window("konsole")
    monkeypatch.setattr(desktop_ops, "get_active_window", lambda: {"caption": "~", "cls": "org.kde.konsole"})
    assert desktop_ops.wrong_window("terminal") is None


def test_reflex_steps_are_checked_before_any_runs(engine):
    assert "Valid ops" in check_reflex_steps([{"op": "wait_ms", "ms": 1}, {"op": "launch_app"}])
    assert "lacks y" in check_reflex_steps([{"op": "click_xy", "x": 1}])
    res = json.loads(engine._dispatch("run_reflex_procedure", {"steps": [{"op": "type", "text": "x"}]})[0])
    assert "window" in res["error"]
    engine.op.run_reflex_procedure.assert_not_called()


# --- brightness and volume ------------------------------------------------------------------


@pytest.fixture
def lamps(real_actions, set_live, monkeypatch):
    """KDE's brightness service with the built-in panel at 30% and the TV at 100%; the TV is watched."""
    set_live("true")
    level = {"display0": 30, "display1": 100}

    def qdbus(_service, path, member, *args):
        name = path.rsplit("/", 1)[1]
        prop = member.rsplit(".", 1)[1]
        if prop == "SetBrightness":
            level[name] = int(args[0])
        return {
            "DisplaysDBusNames": "display0\ndisplay1", "MaxBrightness": "100", "SetBrightness": "",
            "Brightness": str(level.get(name)), "IsInternal": "true" if name == "display0" else "false",
            "Label": "Built-in Screen" if name == "display0" else "LG TV",
        }[prop]

    monkeypatch.setattr(desktop_ops, "qdbus", qdbus)
    monkeypatch.setattr(screen_layout, "_cache", (float("inf"), [HDMI, BUILTIN]))
    screen_layout.FRAME_META.write_text(json.dumps({"width": 3840, "height": 2160, "monitor": "HDMI-A-1"}))
    return level


@pytest.mark.parametrize("monitor,want", [
    ("", (30, 50)), ("HDMI", (30, 50)), ("TV", (30, 50)), ("built-in", (50, 100)), ("tablet", (50, 100)),
    ("other", (50, 100)), ("all", (50, 50)),
])
def test_brightness_changes_only_the_meant_screen(lamps, monitor, want):
    assert desktop_ops.set_level("brightness", percent=50, monitor=monitor)["ok"]
    assert tuple(lamps.values()) == want


def test_brightness_is_not_guessed(lamps):
    screen_layout.FRAME_META.unlink()
    for monitor in ("", "banana"):
        res = desktop_ops.set_level("brightness", percent=50, monitor=monitor)
        assert res["ok"] is False and res["screens"] == ["Built-in Screen", "LG TV"]
    assert tuple(lamps.values()) == (30, 100)


def test_brightness_steps_and_floor(lamps):
    assert desktop_ops.set_level("brightness", change=-10)["brightness_percent"] == {"LG TV": 90}
    assert desktop_ops.set_level("brightness", percent=0)["brightness_percent"] == {"LG TV": 5}
    assert desktop_ops.set_level("volume")["ok"] is False
