"""Failures seen or expected on the real machine: stops, bad model replies, voice, windows."""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import wave
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import zmq
from evdev import ecodes as e
from PIL import Image

from waypilot import agent_daemon, browser_cdp, control_bus, desktop_ops, hotkey_daemon, input_ctrl, voice_asr
from waypilot.screen_layout import Frame
from waypilot.voice_asr import LocalVoiceASR
from waypilot.xdna_vision_client import XdnaZmqDetector


# --- Emergency Stop ---------------------------------------------------------------


@pytest.fixture
def ctl(real_actions, set_live, monkeypatch):
    set_live("true")
    c = input_ctrl.InputController()
    c.frame = Frame(1000, 1000, "workspace")
    c.events = []
    monkeypatch.setattr(input_ctrl.UInput, "write", lambda _self, *ev: c.events.append(ev))
    return c


@pytest.mark.parametrize("act", [
    lambda c: c.drag_abs(0, 0, 900, 900, duration_ms=20000),
    lambda c: c.hold_key("w", hold_ms=20000),
    lambda c: c.type_text("x" * 2000),
    lambda c: c.scroll(-2000),
    lambda c: c.move_rel(5000, 0, steps=5000),
])
def test_stop_interrupts_an_action_and_releases_keys(ctl, act):
    threading.Timer(0.15, control_bus.set_emergency_stop, (True, "test")).start()
    t0 = time.monotonic()
    with pytest.raises(RuntimeError, match="Emergency stop"):
        act(ctl)
    assert time.monotonic() - t0 < 2
    held = set()
    for etype, code, value in ctl.events:
        if etype == e.EV_KEY:
            (held.add if value else held.discard)(code)
    assert held == set()


@pytest.mark.parametrize("call", [
    lambda: desktop_ops.launch_app("steam"),
    lambda: desktop_ops.open_url("example.com"),
    lambda: desktop_ops.focus_window("steam"),
    lambda: desktop_ops.set_clipboard("hi"),
    lambda: browser_cdp.browser_navigate("example.com"),
    lambda: browser_cdp.browser_switch_tab("1"),
    lambda: browser_cdp.browser_click(1),
    lambda: browser_cdp.browser_fill(1, "hi"),
    lambda: browser_cdp.launch_chrome_with_cdp(),
])
def test_stop_blocks_apps_links_and_chrome(real_actions, set_live, call):
    set_live("true")
    control_bus.set_emergency_stop(True, "test")
    res = call()
    assert res["ok"] is False and "Emergency Stop" in res["error"]
    assert real_actions == []


def test_stop_survives_restart_and_damaged_file(monkeypatch):
    control_bus.set_emergency_stop(True, "test")
    daemon = hotkey_daemon.SkydiveHotkeyDaemon()
    daemon.stop_event.set()
    monkeypatch.setattr(hotkey_daemon.signal, "signal", lambda *_: None)
    monkeypatch.setattr(hotkey_daemon.evdev, "list_devices", lambda: [])
    monkeypatch.setattr(daemon, "_detect_npu_badge", lambda: "x")
    daemon.run()
    assert control_bus.is_emergency_stopped()
    control_bus.CONTROL_PATH.write_text("{")
    assert control_bus.is_emergency_stopped()
    control_bus.CONTROL_PATH.unlink()
    assert not control_bus.is_emergency_stopped()


def test_overlay_messages_do_not_erase_each_other():
    threads = [threading.Thread(target=control_bus.publish_npu_badge, args=(f"b{i}",)) for i in range(40)]
    threads += [threading.Thread(target=control_bus.publish_toast, args=("hello",))]
    [t.start() for t in threads]
    [t.join() for t in threads]
    state = control_bus.read_overlay()
    assert state["toast"]["message"] == "hello" and state["npu_badge"].startswith("b")


# --- assistant --------------------------------------------------------------------


def reply(status=200, **msg):
    r = MagicMock(status_code=status, text="parse error")
    r.json.return_value = {"choices": [{"message": {"role": "assistant", **msg}}]}
    r.raise_for_status.side_effect = RuntimeError(f"HTTP {status}") if status >= 400 else None
    return r


def tool(name, args="{}", id="1"):
    return {"id": id, "function": {"name": name, "arguments": args}}


@pytest.fixture
def engine(real_actions, set_live, monkeypatch):
    set_live("true")
    op = MagicMock()
    op.input.dry_run = False
    monkeypatch.setattr(agent_daemon, "ThreeSpeedOperator", lambda **_k: op)
    monkeypatch.setattr(agent_daemon, "LocalVoiceTTS", MagicMock())
    monkeypatch.setattr(agent_daemon, "get_window_context_line", lambda: "")
    eng = agent_daemon.WarmAgentEngine()
    eng.http = MagicMock()
    return eng


def test_malformed_model_reply_is_retried_differently(engine):
    engine.http.post.side_effect = [reply(500), reply(content="Hello")]
    assert engine.run_goal("hi", execute=True)["final"] == "Hello"
    temps = [c.kwargs["json"]["temperature"] for c in engine.http.post.call_args_list]
    assert temps[1] > temps[0]


def test_failed_request_does_not_poison_the_next(engine):
    engine.http.post.side_effect = [reply(400)]
    assert engine.run_goal("bad", execute=True)["ok"] is False
    assert [m["role"] for m in engine.messages] == ["system"]


def test_bad_arguments_go_back_to_the_model(engine):
    engine.http.post.side_effect = [reply(tool_calls=[tool("launch_app", '{"query": ')]), reply(content="Sorry")]
    assert engine.run_goal("open x", execute=True)["ok"] is True
    assert "not valid JSON" in engine.messages[-2]["content"]


def test_running_out_of_steps_is_reported(engine):
    engine.http.post.side_effect = lambda *_a, **_k: reply(tool_calls=[tool("list_workflows")])
    res = engine.run_goal("loop", execute=True, max_turns=2)
    assert res["ok"] is False and "stopped after 2 steps" in res["final"]


def test_interrupt_keeps_history_valid(engine):
    def stop_then_answer(*_a, **_k):
        engine._active_cancel.set()
        return reply(tool_calls=[tool("list_windows", id="a"), tool("list_windows", id="b")])

    engine.http.post.side_effect = stop_then_answer
    assert engine.run_goal("x", execute=True)["final"] == "Interrupted."
    calls = {tc["id"] for m in engine.messages for tc in m.get("tool_calls") or []}
    assert calls <= {m.get("tool_call_id") for m in engine.messages}


def test_new_request_drops_a_slow_model_reply(engine):
    """Real sockets: the model server must see the connection close, so that it stops generating."""
    import httpx

    srv = socket.create_server(("127.0.0.1", 0))
    closed = threading.Event()

    def serve():
        conn, _ = srv.accept()
        while conn.recv(65536):
            pass
        closed.set()

    threading.Thread(target=serve, daemon=True).start()
    engine.http = httpx.Client(timeout=30, trust_env=False)
    engine.cfg.llm.api_url = f"http://127.0.0.1:{srv.getsockname()[1]}/v1"
    threading.Timer(0.4, engine.cancel).start()
    t0 = time.monotonic()
    assert engine.run_goal("slow", execute=True)["final"] == "Interrupted."
    assert time.monotonic() - t0 < 3
    assert closed.wait(2)


def test_only_the_newest_waiting_request_runs(engine):
    ran = []
    gate = threading.Event()

    def post(*_a, **k):
        ran.append(k["json"]["messages"][-1]["content"].split()[-1])
        gate.wait(0.3)
        return reply(content="ok")

    engine.http.post.side_effect = post
    engine._run_lock.acquire()
    threads = []
    for goal in ("first", "second", "third"):
        threads.append(threading.Thread(target=engine.run_goal, args=(goal, True)))
        threads[-1].start()
        time.sleep(0.05)
    engine._run_lock.release()
    [t.join() for t in threads]
    assert ran == ["third"]


# --- windows ------------------------------------------------------------------------


def test_focus_window_tells_the_truth(real_actions, set_live, monkeypatch):
    set_live("true")
    monkeypatch.setattr(desktop_ops, "_read_kwin_reply", lambda _tag: (True, None))
    res = desktop_ops.focus_window("nope")
    assert res["ok"] is False and "No open window" in res["error"]
    monkeypatch.setattr(desktop_ops, "_read_kwin_reply", lambda _tag: (True, {"caption": "Home", "cls": "dolphin"}))
    assert desktop_ops.focus_window("files")["focused"]["cls"] == "dolphin"


@pytest.mark.parametrize("query,want", [
    ("settings", "systemsettings"), ("NVIDIA Settings", "nvidia-settings"), ("the dolphin app", "org.kde.dolphin"),
    ("console", "org.kde.konsole"),
])
def test_launch_app_prefers_exact_names(real_actions, set_live, monkeypatch, query, want):
    set_live("true")
    ids = {"systemsettings": "System Settings", "nvidia-settings": "NVIDIA Settings", "org.kde.dolphin": "Dolphin", "org.kde.konsole": "Konsole"}
    monkeypatch.setattr(desktop_ops, "_scan_desktop_entries", lambda: [{"id": k, "name": v, "path": ""} for k, v in ids.items()])
    assert desktop_ops.launch_app(query)["desktop_id"] == want


# --- vision sidecar -------------------------------------------------------------------


def test_detector_recovers_after_a_stall():
    """One missed reply used to leave the socket unusable until Waypilot restarted."""
    ctx = zmq.Context.instance()
    srv = ctx.socket(zmq.ROUTER)
    port = srv.bind_to_random_port("tcp://127.0.0.1")
    stop, skipped = threading.Event(), []

    def serve():
        while not stop.is_set():
            if not srv.poll(50):
                continue
            who, _, head, *_rest = srv.recv_multipart()
            if b"model_request" in head:
                srv.send_multipart([who, b"", json.dumps({"model_loaded": True, "width": 32, "height": 32}).encode()])
            elif not skipped:
                skipped.append(1)
            else:
                srv.send_multipart([who, b"", np.array([0, 0.9, 0, 0, 1, 1], dtype=np.float32).tobytes()])

    t = threading.Thread(target=serve)
    t.start()
    det = XdnaZmqDetector(f"tcp://127.0.0.1:{port}", timeout_ms=300)
    assert det.connect()
    dets, _ = det.detect(Image.new("RGB", (64, 64)))
    stop.set()
    t.join()
    srv.close(0)
    assert skipped and len(dets) == 1
    assert det.detect(Image.new("RGB", (64, 64))) == ([], 0.0) and not det.is_ready


# --- voice ------------------------------------------------------------------------------


def make_wav(path, amplitude, seconds=2.0):
    t = np.arange(int(16000 * seconds)) / 16000
    pcm = (np.sin(t * 2000) * amplitude * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(pcm.tobytes())
    return path


def asr_that_hears(text, logprob=-0.3):
    asr = LocalVoiceASR(vocabulary="Foobar")
    asr._model = MagicMock()
    asr._model.transcribe.return_value = ([SimpleNamespace(text=text, avg_logprob=logprob)] if text else [], None)
    return asr


def test_good_speech_is_accepted_and_quiet_speech_is_raised(tmp_path):
    asr = asr_that_hears(" open Dolphin")
    heard = asr.transcribe_wav(make_wav(tmp_path / "a.wav", 0.1))
    assert (heard.text, heard.problem) == ("open Dolphin", "")
    args = asr._model.transcribe.call_args
    assert np.abs(args.args[0]).max() == pytest.approx(0.9, abs=0.01)
    assert "Names: Foobar, Waypilot" in args.kwargs["initial_prompt"]


@pytest.mark.parametrize("amplitude,text,logprob,problem", [
    (0.0005, "you", -0.2, "No sound"),
    (0.3, "", 0, "No speech"),
    (0.3, "scroll down " * 20, -0.2, "Didn't catch"),
    (0.3, "Good-bye, nothing.", -1.4, "Didn't catch"),
    (0.3, "Subs by www.zeoranger.co.uk", -0.52, "Didn't catch"),
    (0.3, "Go. Go. Go. Go. Go. Go.", -0.1, "Didn't catch"),
])
def test_unclear_speech_is_never_acted_on(tmp_path, monkeypatch, capsys, amplitude, text, logprob, problem):
    path = make_wav(tmp_path / "a.wav", amplitude)
    daemon = hotkey_daemon.SkydiveHotkeyDaemon()
    daemon.asr = asr_that_hears(text, logprob)
    daemon.recorder = MagicMock()
    daemon.recorder.stop.return_value = (path, 2.0)
    daemon._ptt_active = True
    daemon._dispatch_qwen4 = MagicMock()
    daemon._stop_ptt_and_transcribe()
    deadline = time.monotonic() + 3
    while path.exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    daemon._dispatch_qwen4.assert_not_called()
    assert problem in control_bus.read_overlay()["toast"]["message"]
    if text:
        assert text.strip() not in capsys.readouterr().out


@pytest.mark.parametrize("text,score,ok", [
    ("Switch screens.", -0.54, True), ("Switch screens.", -0.75, False),
    ("Subs by www.zeoranger.co.uk", -0.52, False), ("Open", -0.6, False),
    ("Switch to Chrome.", -0.6, False), ("Switch to Steam.", -0.6, True), ("Open open open open", -0.6, False),
])
def test_short_commands_may_score_a_little_lower(tmp_path, text, score, ok):
    heard = asr_that_hears(text, score).transcribe_wav(make_wav(tmp_path / "a.wav", 0.3))
    assert (heard.problem == "") is ok


def test_distorted_speech_names_the_microphone(tmp_path):
    heard = asr_that_hears("The Boom Puffin Scrubbing!", -1.2).transcribe_wav(make_wav(tmp_path / "a.wav", 1.0))
    assert heard.too_loud and "too loud" in heard.problem


def test_recording_with_unfinished_header_is_read(tmp_path):
    path = make_wav(tmp_path / "a.wav", 0.5, seconds=1)
    raw = bytearray(path.read_bytes())
    raw[40:44] = b"\0\0\0\0"
    path.write_bytes(raw)
    assert len(voice_asr.read_pcm(path)) == 16000


def test_speech_model_falls_back_when_download_fails(monkeypatch):
    def load(name, **_k):
        if name != "base.en":
            raise OSError("offline")
        return "model"

    monkeypatch.setattr(voice_asr, "WhisperModel", load)
    asr = LocalVoiceASR("small.en")
    asr.load()
    assert (asr._model, asr.model_name) == ("model", "base.en")


# --- keyboards ----------------------------------------------------------------------------


def test_keyboards_can_come_and_go(monkeypatch):
    paths = ["/dev/input/event1"]
    monkeypatch.setattr(hotkey_daemon.evdev, "list_devices", lambda: list(paths))
    daemon = hotkey_daemon.SkydiveHotkeyDaemon()
    opened = []

    def open_keyboards(new):
        opened.extend(new)
        return [SimpleNamespace(name=p, path=p, close=lambda: None) for p in new]

    daemon._open_keyboards = open_keyboards
    sel = MagicMock()
    daemon._rescan_keyboards(sel)
    daemon._rescan_keyboards(sel)
    paths.append("/dev/input/event2")
    daemon._rescan_keyboards(sel)
    assert opened == ["/dev/input/event1", "/dev/input/event2"]
    daemon.pressed = {1}
    daemon._drop_keyboard(sel, SimpleNamespace(name="x", path="/dev/input/event1", close=lambda: None))
    assert daemon.pressed == set()
    daemon._rescan_keyboards(sel)
    assert opened[-1] == "/dev/input/event1"


@pytest.mark.parametrize("answers,sleeps", [
    (["event3", "event3\nevent7", "event3\nevent7\nevent8"], 3),
    ([None], 1),
])
def test_first_action_waits_until_kwin_has_the_devices(monkeypatch, answers, sleeps):
    ctrl = input_ctrl.InputController()
    slept = []
    ctrl._sleep = slept.append
    replies = iter(answers)
    monkeypatch.setattr(input_ctrl, "qdbus", lambda *_a: next(replies))
    ctrl._wait_for_kwin([SimpleNamespace(device=SimpleNamespace(path=f"/dev/input/event{n}")) for n in (7, 8)])
    assert len(slept) == sleeps


class FakeKeyboard:
    """Delivers batches of (code, value, time) one read at a time, then ends the daemon's loop."""

    name, path = "Toshy keyboard", "/dev/input/event1"

    def __init__(self, daemon, batches, held=()):
        self.daemon, self.batches, self.held = daemon, list(batches), list(held)
        self.readable, self.writable = os.pipe()
        os.write(self.writable, b"x" * len(self.batches))

    def fileno(self):
        return self.readable

    def read(self):
        os.read(self.readable, 1)
        batch = self.batches.pop(0)
        if batch is OSError:
            raise OSError("no such device")
        if not self.batches:
            self.daemon.stop_event.set()
        return [SimpleNamespace(type=e.EV_KEY, code=c, value=v, timestamp=lambda t=t: t) for c, v, t in batch]

    def active_keys(self):
        return self.held

    def close(self):
        pass


@pytest.fixture
def hotkeys(monkeypatch):
    d = hotkey_daemon.SkydiveHotkeyDaemon()
    d.recorders = []

    def new_recorder(*_a):
        d.recorders.append(MagicMock(stop=MagicMock(return_value=(None, 0.0))))
        return d.recorders[-1]

    monkeypatch.setattr(hotkey_daemon, "PushToTalkRecorder", new_recorder)
    d.recorder = new_recorder()
    monkeypatch.setattr(hotkey_daemon.signal, "signal", lambda *_: None)
    monkeypatch.setattr(hotkey_daemon.evdev, "list_devices", lambda: [FakeKeyboard.path])
    monkeypatch.setattr(hotkey_daemon, "notify", lambda *_a: None)
    monkeypatch.setattr(hotkey_daemon, "send_daemon_request", lambda *_a, **_k: None)
    monkeypatch.setattr(d, "_detect_npu_badge", lambda: "x")
    monkeypatch.setattr(d, "_background_ring_worker", lambda: None)
    monkeypatch.setattr(d.asr, "load", lambda: None)
    d._launch_command_bar = MagicMock()

    def play(*batches, held=()):
        keyboard = FakeKeyboard(d, batches, held)
        d._open_keyboards = lambda new: [keyboard] if new else []
        d.run()
        return keyboard

    d.play = play
    return d


def wait_until(check, timeout_s=3.0):
    deadline = time.monotonic() + timeout_s
    while not check() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert check()


@pytest.mark.parametrize("key,resumed", [(e.KEY_U, True), (e.KEY_R, False)])  # Spectacle records the screen with R
def test_resume_key(hotkeys, key, resumed):
    control_bus.set_emergency_stop(True, "test")
    hotkeys.play([(e.KEY_LEFTMETA, 1, 0.0), (e.KEY_LEFTALT, 1, 0.0), (key, 1, 0.0)])
    assert control_bus.is_emergency_stopped() is not resumed


# What Toshy's keyboard sent on the real machine.
COPILOT_DOWN = [(e.KEY_LEFTALT, 1, 0.0), (e.KEY_LEFTSHIFT, 1, 0.0), (e.KEY_F23, 1, 0.0)]


def copilot_up(t):
    return [(e.KEY_F23, 0, t), (e.KEY_LEFTSHIFT, 0, t), (e.KEY_LEFTALT, 0, t)]


@pytest.mark.parametrize("stopped", [False, True])  # like Ctrl+Win+Space, typing opens during Emergency Stop
def test_copilot_tap_opens_the_command_bar(hotkeys, tmp_path, capsys, stopped):
    control_bus.set_emergency_stop(stopped, "test")
    first = hotkeys.recorder
    wav = make_wav(tmp_path / "tap.wav", 0.3)
    first.stop.return_value = (wav, 0.05)
    hotkeys.asr.transcribe_wav = MagicMock()
    control_bus.publish_toast("before")
    hotkeys.play(COPILOT_DOWN, copilot_up(0.05))
    hotkeys._launch_command_bar.assert_called_once()
    first.start.assert_called_once()
    wait_until(lambda: not wav.exists())
    time.sleep(0.4)  # past the moment when a hold would show Listening
    hotkeys.asr.transcribe_wav.assert_not_called()
    assert "the Copilot key held for 0.05 s: tap" in capsys.readouterr().out
    if not stopped:
        assert control_bus.read_overlay()["toast"]["message"] == "before"


@pytest.mark.parametrize("stopped", [False, True])
def test_copilot_hold_talks(hotkeys, tmp_path, monkeypatch, stopped):
    control_bus.set_emergency_stop(stopped, "test")
    first = hotkeys.recorder
    first.stop.return_value = (make_wav(tmp_path / "hold.wav", 0.3), 2.2)
    hotkeys.asr = asr_that_hears("Open Dolphin.", -0.1)
    hotkeys.asr.load = lambda: None
    sent = []
    monkeypatch.setattr(hotkey_daemon, "send_daemon_request", lambda req, **_k: sent.append(req) or {})
    repeats = [[(e.KEY_F23, 2, 0.5 + n / 30)] for n in range(58)]
    hotkeys.play(COPILOT_DOWN, *repeats, copilot_up(2.2))
    first.start.assert_called_once()
    hotkeys._launch_command_bar.assert_not_called()
    if stopped:
        wait_until(lambda: "is stopped" in ((control_bus.read_overlay().get("toast") or {}).get("message") or ""))
    else:
        wait_until(lambda: any(r["cmd"] == "ask" for r in sent))
    asked = [r["goal"] for r in sent if r["cmd"] == "ask"]
    assert asked == ([] if stopped else ["Open Dolphin."])


@pytest.mark.parametrize("overlay_runs", [True, False])
def test_missing_overlay_is_reported_when_typing(monkeypatch, overlay_runs):
    d = hotkey_daemon.SkydiveHotkeyDaemon()
    told = []
    monkeypatch.setattr(hotkey_daemon, "notify", lambda *a: told.append(a))
    timer = MagicMock()
    monkeypatch.setattr(hotkey_daemon.threading, "Timer", timer)
    d._launch_command_bar()
    assert control_bus.read_overlay()["typing_at"]
    if overlay_runs:
        assert control_bus.clear_typing_request()
    timer.call_args.args[1]()
    assert bool(told) is not overlay_runs
    assert "typing_at" not in control_bus.read_overlay()  # it must not open later by surprise


def test_listening_is_shown_once_it_is_a_hold(hotkeys):
    hotkeys._start_ptt(e.KEY_F23, None, 0.0)
    assert not control_bus.read_overlay().get("toast")
    wait_until(lambda: "Let go of the Copilot key" in ((control_bus.read_overlay().get("toast") or {}).get("message") or ""))


def test_microphone_stops_when_the_keyboard_disappears(hotkeys):
    first = hotkeys.recorder
    keyboard = FakeKeyboard(hotkeys, [COPILOT_DOWN, OSError])
    opened = iter([[keyboard]])

    def open_keyboards(_new):
        found = next(opened, None)
        if found is None:
            hotkeys.stop_event.set()
        return found or []

    hotkeys._open_keyboards = open_keyboards
    hotkeys._stop_ptt_and_transcribe = MagicMock()
    hotkeys.run()
    wait_until(lambda: first.stop.called)
    hotkeys._stop_ptt_and_transcribe.assert_not_called()
    hotkeys._launch_command_bar.assert_not_called()
    assert not hotkeys._ptt_active


@pytest.mark.parametrize("held,age,idle,stops", [
    ([e.KEY_F23], 5, True, False), ([], 5, True, True), ([], 5, False, False), ([e.KEY_F23], 61, False, True),
])
def test_lost_release_turns_the_microphone_off(hotkeys, held, age, idle, stops):
    first = hotkeys.recorder
    hotkeys._start_ptt(e.KEY_F23, FakeKeyboard(hotkeys, [], held), 0.0)
    hotkeys._ptt_started -= age
    hotkeys._check_talk_key(idle)
    assert hotkeys._ptt_active is not stops
    if stops:
        wait_until(lambda: first.stop.called)
        assert "Nothing was sent" in control_bus.read_overlay()["toast"]["message"]


def test_ordinary_keypresses_do_not_enter_desktop_replay(hotkeys):
    hotkeys.play([(e.KEY_A, 1, 0.0), (e.KEY_A, 0, 0.1)])
    assert not getattr(hotkeys, "recent_keys", ())
    assert not hotkeys.pressed
