"""live_execute = false must stop every entry point from acting for real.

Acting cases also run with live_execute = true and must then hit a tripwire, which
proves that the tripwires work and that dry-run is not passing for another reason.
"""
from __future__ import annotations

import asyncio
import json
import sys
from unittest.mock import MagicMock

import pytest

from waypilot import agent_daemon, browser_cdp, cli, config, control_bus, desktop_game_mcp, desktop_ops
from waypilot import hotkey_daemon, qwen4_agent, qwen4_operator_demo, typed_command, workflows, xdna_vision_client
from waypilot.reflex_engine import ThreeSpeedOperator
from waypilot.screen_layout import Frame
from waypilot.xdna_vision_client import ScreenElement

BOTH = pytest.mark.parametrize("live", [False, True], ids=["dry", "live"])

STEPS = {
    "launch_app": {"query": "steam"},
    "focus_window": {"query": "steam"},
    "open_url": {"url": "example.com"},
    "paste_text": {"text": "hi", "press_enter": True},
    "type_text": {"text": "hi"},
    "hold_key": {"key": "a"},
    "scroll": {"clicks": 1},
    "click_xy": {"x": 1, "y": 1},
    "drag": {"x1": 1, "y1": 1, "x2": 9, "y2": 9},
    "browser_navigate": {"url": "example.com"},
    "browser_switch_tab": {"query": "1"},
}
REFLEX_STEPS = [
    {"op": "hold_key", "key": "a"},
    {"op": "click_xy", "x": 1, "y": 1},
    {"op": "move_rel", "dx": 1, "dy": 1},
    {"op": "type", "text": "a", "window": "steam"},
]
# Tools that act, with arguments. Every other tool must be listed as harmless below.
AGENT_ACTS = {
    **STEPS,
    "paste_text": {"text": "hi", "press_enter": True, "window": "steam"},
    "type_text": {"text": "hi", "window": "steam"},
    "set_level": {"setting": "volume", "percent": 50},
    "click_element": {"element_id": 1},
    "run_reflex_procedure": {"steps": REFLEX_STEPS},
    "browser_click": {"wp_id": 1},
    "browser_fill": {"wp_id": 1, "text": "hi"},
    "run_workflow": {"name": "everything"},
}
MCP_ACTS = {
    **AGENT_ACTS,
    "paste_text": {"text": "hi"},
    "move_mouse_rel": {"dx": 1, "dy": 1},
    "run_reflex_procedure": {"steps_json": json.dumps(REFLEX_STEPS)},
}
# These only look, or change Waypilot's own files (memory, workflows, repro bundles).
HARMLESS = {
    "see_screen", "zoom_region", "get_screen_state", "analyze_screen_flm", "inspect_crop", "npu_status",
    "list_windows", "browser_list_tabs", "browser_get_elements", "browser_read_page", "read_clipboard",
    "find_recent_files", "get_debug_history", "save_repro_bundle", "remember_fact", "forget_fact",
    "save_workflow", "list_workflows", "delete_workflow", "switch_monitor",
    "system_info", "wait_for_text",
}


def check(acted: list[str], live: bool) -> None:
    if live:
        assert acted, "tripwire never fired with live_execute = true"
    else:
        assert acted == []


def toml(live: bool) -> str:
    return "true" if live else "false"


@pytest.fixture(autouse=True)
def no_ocr_model(monkeypatch):
    monkeypatch.setattr(xdna_vision_client, "RapidOCR", MagicMock())  # slow to load, never used here


def make_op() -> ThreeSpeedOperator:
    op = ThreeSpeedOperator(zmq_endpoint=None, dry_run=False)  # caller asks for live
    op.last_elements = [ScreenElement(id=1, kind="text", label="OK", cx=5, cy=5, bbox=(0, 0, 9, 9), score=1.0)]
    op.input.frame = Frame(100, 100, "workspace")
    op.capturer = MagicMock()
    op.capturer._try_pipewire_shm.return_value = None
    return op


def save_everything() -> None:
    res = workflows.save_workflow("everything", "", [{"op": k, **v} for k, v in STEPS.items()])
    assert res["ok"], res


@pytest.fixture
def engine(real_actions, set_live, monkeypatch):
    set_live("true")  # the daemon starts live; each test then edits the config under it
    monkeypatch.setattr(agent_daemon, "ThreeSpeedOperator", lambda **_k: make_op())
    monkeypatch.setattr(agent_daemon, "LocalVoiceTTS", MagicMock())
    return agent_daemon.WarmAgentEngine()


# --- config -----------------------------------------------------------------


@pytest.mark.parametrize(
    "value,allowed", [("true", True), ("false", False), ('"false"', False), ("0", False), ("fals", False)]
)
def test_config_values(set_live, value, allowed):
    set_live(value)
    assert config.live_execution_allowed() is allowed
    assert config.load_config().control.live_execute is allowed


def test_missing_config_keeps_live_default():
    assert not config.CONFIG_PATH.exists()
    assert config.live_execution_allowed() is True


@pytest.mark.parametrize("var", ["WAYPILOT_DRY_RUN", "XDNA_DRY_RUN"])
def test_environment_forces_dry_run(set_live, monkeypatch, var):
    set_live("true")
    monkeypatch.setenv(var, "1")
    assert config.live_execution_allowed() is False


# --- lowest level: the functions that touch the desktop -----------------------


@BOTH
@pytest.mark.parametrize(
    "call",
    [
        lambda: desktop_ops.launch_app("steam"),
        lambda: desktop_ops.launch_app("chrome"),
        lambda: desktop_ops.open_url("example.com"),
        lambda: desktop_ops.focus_window("steam"),
        lambda: desktop_ops.set_clipboard("hi"),
        lambda: desktop_ops.show_desktop(),
        lambda: browser_cdp.launch_chrome_with_cdp(),
        lambda: browser_cdp.browser_navigate("example.com"),
        lambda: browser_cdp.browser_navigate("example.com", new_tab=True),
        lambda: browser_cdp.browser_switch_tab("1"),
        lambda: browser_cdp.browser_click(1),
        lambda: browser_cdp.browser_fill(1, "hi"),
    ],
)
def test_desktop_and_browser_functions(real_actions, set_live, live, call):
    set_live(toml(live))
    call()
    check(real_actions, live)


def test_config_edit_applies_to_running_controller(real_actions, set_live):
    set_live("true")
    ctl = make_op().input
    ctl.hold_key("a")
    assert real_actions
    set_live("false")
    real_actions.clear()
    assert ctl.hold_key("a").dry_run is True
    assert real_actions == []


# --- agent daemon (typed, voice and `waypilot ask`) ---------------------------


def test_every_agent_tool_is_classified():
    names = {t["function"]["name"] for t in agent_daemon.DAEMON_TOOLS_SCHEMA + qwen4_agent.TOOLS_SCHEMA}
    assert names - HARMLESS == names & set(AGENT_ACTS)


@BOTH
@pytest.mark.parametrize("tool", sorted(AGENT_ACTS))
def test_daemon_goal(engine, real_actions, set_live, live, tool):
    """A request that says execute=True, as an old or careless client would send."""
    save_everything()
    set_live(toml(live))
    call = {"id": "1", "function": {"name": tool, "arguments": json.dumps(AGENT_ACTS[tool])}}
    engine._clicks.refusal = lambda *_a: None  # test_click_target.py covers clicks without a look
    engine.http = MagicMock()
    engine.http.post.return_value.json.side_effect = [
        {"choices": [{"message": {"role": "assistant", "tool_calls": [call]}}]},
        {"choices": [{"message": {"role": "assistant", "content": "done"}}]},
    ]
    res = engine.run_goal("do it with the volume", execute=True)
    assert res["ok"] and (res["final"] == "done" if live else res["final"].startswith("Dry run: I would ")), res
    assert "use " not in res["final"], "action_check.would_do() does not know this tool"
    assert '"error"' not in res["log"], res["log"]
    check(real_actions, live)


@BOTH
def test_daemon_workflow(engine, real_actions, set_live, live):
    save_everything()
    set_live(toml(live))
    res = engine.run_saved_workflow("everything", execute=True)
    assert res["ok"] and res["dry_run"] is not live
    check(real_actions, live)


@BOTH
@pytest.mark.parametrize("tool", ["click_element", "click_xy", "hold_key", "type_text", "run_reflex_procedure"])
def test_one_shot_agent(real_actions, set_live, live, tool):
    set_live(toml(live))
    qwen4_agent.dispatch_tool(make_op(), MagicMock(), tool, AGENT_ACTS[tool])
    check(real_actions, live)


# --- workflows ----------------------------------------------------------------


def test_every_workflow_op_is_covered():
    assert workflows.SUPPORTED_OPS == set(STEPS) | {"wait_ms", "toast"}


@BOTH
@pytest.mark.parametrize("kind", sorted(STEPS))
def test_workflow_step(real_actions, set_live, live, kind):
    set_live(toml(live))
    workflows.save_workflow("one", "", [{"op": kind, **STEPS[kind]}])
    assert workflows.run_workflow("one", make_op(), dry_run=False)["dry_run"] is not live
    check(real_actions, live)


def test_workflow_leaves_requested_mode_unchanged(real_actions, set_live):
    save_everything()
    set_live("false")
    op = make_op()
    workflows.run_workflow("everything", op)
    set_live("true")
    assert op.input.dry_run is False


# --- MCP server -----------------------------------------------------------------


def test_every_mcp_tool_is_classified():
    names = {t.name for t in asyncio.run(desktop_game_mcp.mcp.list_tools())}
    assert names - HARMLESS == set(MCP_ACTS)


@BOTH
@pytest.mark.parametrize("tool", sorted(MCP_ACTS))
def test_mcp_tool(real_actions, set_live, monkeypatch, live, tool):
    save_everything()
    set_live(toml(live))
    monkeypatch.setattr(desktop_game_mcp, "_operator", make_op())
    getattr(desktop_game_mcp, tool)(**MCP_ACTS[tool])
    check(real_actions, live)


# --- voice hotkey ---------------------------------------------------------------


@BOTH
@pytest.mark.parametrize("pref", [None, "execute"])
@pytest.mark.parametrize("daemon_up", [True, False])
def test_voice_command(real_actions, set_live, monkeypatch, tmp_path, live, pref, daemon_up):
    set_live(toml(live))
    pref_file = tmp_path / "exec_mode"
    if pref:
        pref_file.write_text(pref)
    monkeypatch.setattr(hotkey_daemon, "EXEC_PREF_FILE", pref_file)
    send = MagicMock(return_value={"ok": True} if daemon_up else None)
    popen = MagicMock()
    monkeypatch.setattr(hotkey_daemon, "send_daemon_request", send)
    monkeypatch.setattr(hotkey_daemon.subprocess, "Popen", popen)
    hotkey_daemon.SkydiveHotkeyDaemon._dispatch_qwen4(MagicMock(), "open steam", "Voice", from_voice=True)
    assert send.call_args.args[0]["execute"] is live
    if not daemon_up:
        assert ("--execute" in popen.call_args.args[0]) is live


def test_saved_dry_run_preference_still_works(set_live, monkeypatch, tmp_path):
    set_live("true")
    pref = tmp_path / "exec_mode"
    pref.write_text("dry_run")
    monkeypatch.setattr(hotkey_daemon, "EXEC_PREF_FILE", pref)
    assert hotkey_daemon._want_live_execute() is False


# --- the type box in the overlay ---------------------------------------------------


@BOTH
@pytest.mark.parametrize("text", ["open steam", "/run everything"])
@pytest.mark.parametrize("daemon_up", [True, False])
def test_typed_command(set_live, monkeypatch, tmp_path, live, text, daemon_up):
    monkeypatch.setattr(typed_command, "EXEC_PREF_FILE", tmp_path / "exec_mode")
    typed_command.EXEC_PREF_FILE.write_text("execute")
    set_live(toml(live))
    send = MagicMock(return_value=daemon_up)
    popen = MagicMock()
    monkeypatch.setattr(typed_command, "send_agentd", send)
    monkeypatch.setattr(typed_command.subprocess, "Popen", popen)
    typed_command.submit(text)
    assert send.call_args.args[0]["execute"] is live
    assert control_bus.read_overlay()["toast"]["dry_run"] is not live
    if not daemon_up:
        assert ("--execute" in popen.call_args.args[0]) is live


def test_question_mark_and_mode_button_choose_dry_run(set_live, monkeypatch, tmp_path):
    monkeypatch.setattr(typed_command, "EXEC_PREF_FILE", tmp_path / "exec_mode")
    send = MagicMock(return_value=True)
    monkeypatch.setattr(typed_command, "send_agentd", send)
    set_live("true")
    typed_command.submit("? open steam")
    assert send.call_args.args[0] == {"cmd": "ask", "goal": "open steam", "execute": False}
    assert typed_command.toggle_live() is False and typed_command.wants_live() is False
    assert typed_command.toggle_live() is True and typed_command.wants_live() is True


def test_mode_button_cannot_unlock(set_live, monkeypatch, tmp_path):
    monkeypatch.setattr(typed_command, "EXEC_PREF_FILE", tmp_path / "exec_mode")
    typed_command.EXEC_PREF_FILE.write_text("execute")
    set_live("false")
    assert typed_command.toggle_live() is False and typed_command.wants_live() is False
    assert typed_command.EXEC_PREF_FILE.read_text() == "execute"  # saved choice is kept for later


@BOTH
def test_yes_button_obeys_the_config(set_live, monkeypatch, live):
    set_live(toml(live))
    send = MagicMock(return_value=True)
    monkeypatch.setattr(typed_command, "send_agentd", send)
    typed_command.ask("yes", live=True)
    assert send.call_args.args[0] == {"cmd": "ask", "goal": "yes", "execute": live}


# --- CLI ----------------------------------------------------------------------------


@BOTH
@pytest.mark.parametrize("argv", [["ask", "--execute", "open steam"], ["workflow", "run", "everything", "--execute"]])
def test_cli_execute_flag(set_live, monkeypatch, capsys, live, argv):
    set_live(toml(live))
    send = MagicMock(return_value={"ok": True, "final": "done"})
    monkeypatch.setattr(agent_daemon, "send_daemon_request", send)
    monkeypatch.setattr(sys, "argv", ["waypilot", *argv])
    with pytest.raises(SystemExit) as ex:
        cli.main()
    assert ex.value.code == 0
    assert send.call_args.args[0]["execute"] is live
    assert ("--execute ignored" in capsys.readouterr().err) is not live


@BOTH
def test_cli_workflow_without_daemon(real_actions, set_live, monkeypatch, live):
    save_everything()
    set_live(toml(live))
    monkeypatch.setattr(sys, "argv", ["waypilot", "workflow", "run", "everything", "--execute"])
    with pytest.raises(SystemExit):
        cli.main()
    check(real_actions, live)


@BOTH
def test_cli_chrome(real_actions, set_live, monkeypatch, live):
    set_live(toml(live))
    monkeypatch.setattr(sys, "argv", ["waypilot", "chrome"])
    with pytest.raises(SystemExit):
        cli.main()
    check(real_actions, live)


@BOTH
def test_operator_demo_execute_flag(real_actions, set_live, monkeypatch, live):
    set_live(toml(live))
    op = make_op()
    op.observe = lambda **_k: {"npu_connected": False, "timings": {}, "elements": [], "screen_size": [9, 9], "text": ""}
    monkeypatch.setattr(qwen4_operator_demo, "ThreeSpeedOperator", lambda **_k: op)
    client = MagicMock()
    client.return_value.__enter__.return_value.post.return_value.json.return_value = {
        "choices": [{"message": {"content": '{"action": "click_element", "id": 1}'}}]
    }
    monkeypatch.setattr(qwen4_operator_demo.httpx, "Client", client)
    monkeypatch.setattr(sys, "argv", ["demo", "--execute", "click OK"])
    qwen4_operator_demo.main()
    check(real_actions, live)


def test_harness_blocks_real_input_devices():
    """Tests must never open physical /dev/input mice/touchpads via Hands."""
    from waypilot import hands

    assert hands._pointers() == []
