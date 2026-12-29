"""A spoken "type hello and press enter": shown first, cancelled by voice or key, and never run unasked in a terminal."""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest
from evdev import ecodes as e

from test_click_target import engine as click_engine  # noqa: F401
from test_reliability import hotkeys  # noqa: F401
from test_speed import engine  # noqa: F401
from waypilot import action_check, agent_daemon, close_guard, control_bus, corrections, desktop_ops, hands, hotkey_daemon, quick_commands, sending, trace, voice_tts
from waypilot.bar_view import COUNTDOWN, look, ring
from waypilot.continuous_voice import Segmenter
from waypilot.voice_asr import Transcript

SAID = "Type hello and press enter."
KATE = {"cls": "org.kde.kate", "caption": "notes", "active": True, "id": "1"}
KONSOLE = {"cls": "org.kde.konsole", "caption": "~", "active": True, "id": "2"}


@pytest.fixture
def quick(engine, monkeypatch):  # noqa: F811
    """Real countdowns, but short ones."""
    monkeypatch.setattr(sending, "SHORTEST_S", 0.25)
    monkeypatch.setattr(sending, "WORDS_PER_S", 100.0)
    monkeypatch.setattr(sending, "GRACE_S", 0.05)
    monkeypatch.setattr(sending, "SPEAKING_LIMIT_S", 0.4)
    front = {"now": KATE}
    monkeypatch.setattr(agent_daemon, "list_windows", lambda: [front["now"]])
    monkeypatch.setattr(agent_daemon, "get_active_window", lambda: front["now"])
    engine.front, engine.done = front, []
    real = engine._dispatch_checked
    engine._dispatch_checked = lambda name, args: engine.done.append(name) or real(name, args)
    return engine


def during(act, hears=True):
    """Do this as soon as a countdown is on the screen."""
    def _run():
        limit = time.monotonic() + 3
        while not (count := control_bus.read_overlay().get("countdown")) and time.monotonic() < limit:
            time.sleep(0.01)
        if hears:
            control_bus.answer_countdown(count["id"], "hearing")
        act(count)

    thread = threading.Thread(target=_run)
    thread.start()
    return thread


@pytest.mark.parametrize("request_,want", [
    (SAID, True), ("type see you at 5, then hit enter", True), ("write hi to Sam and send it", True), ("type hello", False), ("press enter", False),
    ("open Chrome and scroll down", False), ("search for how to type and dance", False), ("click the search box and type cats and press return", True),
])
def test_what_is_read_back(request_, want):
    assert sending.sends(request_) == want


def test_long_text_gets_more_time():
    assert sending.read_seconds(SAID) == 2.0 and sending.read_seconds("word " * 20) == 5.0 and sending.read_seconds("word " * 900) == 15.0


def test_shown_and_then_sent(quick):
    seen = []
    watcher = during(lambda count: seen.append((count["text"], count["dry_run"], list(quick.done))))
    started = time.monotonic()
    res = quick.run_goal(SAID, False, from_voice=True)
    watcher.join()
    assert seen == [(f"Typing into Kate. I heard: {SAID}", True, [])]
    assert quick.done == ["paste_text", "hold_key"] and time.monotonic() - started >= 0.25
    assert res["final"] == 'Dry run: I would type "hello" in Kate, then press enter.'
    assert "countdown" not in control_bus.read_overlay()


def test_typed_commands_and_plain_typing_do_not_wait(quick, monkeypatch):
    monkeypatch.setattr(quick, "_count_down", lambda: pytest.fail("no countdown here"))
    quick.run_goal(SAID, False)
    quick.run_goal("type hello", False, from_voice=True)
    assert quick.done == ["paste_text", "hold_key", "paste_text"]


@pytest.mark.parametrize("by", ["key", "voice", "click", "talk"])
def test_cancel_types_nothing(quick, by):
    watcher = during(lambda _count: control_bus.cancel_countdown(by))
    res = quick.run_goal(SAID, False, from_voice=True)
    watcher.join()
    assert not res["ok"] and quick.done == []
    assert (control_bus.read_overlay().get("toast") or {}).get("message", "").startswith("Cancelled")


def test_correction_after_a_cancel_is_still_sent(quick):
    watcher = during(lambda _count: control_bus.cancel_countdown("talk"))
    quick.run_goal(SAID, False, from_voice=True)
    watcher.join()
    watcher = during(lambda _count: None)
    final = quick.run_goal("No, I meant goodbye.", False, from_voice=True)["final"]
    watcher.join()
    assert final == 'Dry run: I would type "goodbye" in Kate, then press enter.'
    assert corrections.rewrite("no, take a screenshot", "open chrome") == "take a screenshot"


def test_emergency_stop_and_a_newer_request_end_it(quick, set_live):
    set_live("true")
    watcher = during(lambda _count: control_bus.set_emergency_stop(True))
    assert not quick.run_goal(SAID, True, from_voice=True)["ok"] and quick.done == []
    watcher.join()
    control_bus.set_emergency_stop(False)
    watcher = during(lambda _count: quick._supersede())
    assert not quick.run_goal(SAID, False, from_voice=True)["ok"] and quick.done == []
    watcher.join()


def test_it_waits_for_somebody_who_is_speaking(quick):
    def _speak(count, end):
        control_bus.answer_countdown(count["id"], "speaking")
        time.sleep(0.45)
        control_bus.answer_countdown(count["id"], end, "voice")

    for end, done in (("cancel", []), ("quiet", ["paste_text", "hold_key"])):
        quick.done.clear()
        watcher = during(lambda count, end=end: _speak(count, end))
        quick.run_goal(SAID, False, from_voice=True)
        watcher.join()
        assert quick.done == done
    watcher = during(lambda count: control_bus.answer_countdown(count["id"], "speaking"))  # and then the listener dies
    quick.done.clear()
    assert "could not tell" in quick.run_goal(SAID, False, from_voice=True)["final"] and quick.done == []
    watcher.join()


def test_another_window_in_front_gets_nothing(quick):
    watcher = during(lambda _count: quick.front.update(now={**KATE, "id": "9"}))
    assert "Another window" in quick.run_goal(SAID, False, from_voice=True)["final"] and quick.done == []
    watcher.join()


def test_a_window_that_comes_and_goes_stops_it_too(quick, monkeypatch):
    monkeypatch.setattr(agent_daemon, "FRONT_CHECK_S", 0.02)

    def _flash(_count):
        quick.front["now"] = {**KATE, "id": "9"}
        time.sleep(0.1)
        quick.front["now"] = KATE

    watcher = during(_flash)
    assert "Another window" in quick.run_goal(SAID, False, from_voice=True)["final"] and quick.done == []
    watcher.join()


@pytest.mark.parametrize("fails", ["never", "later"])
def test_without_a_microphone_it_asks(quick, monkeypatch, fails):
    monkeypatch.setattr(sending, "MIC_S", 0.15)
    watcher = during(lambda count: control_bus.answer_countdown(count["id"], "deaf") if fails == "later" else None, hears=fails == "later")
    final = quick.run_goal(f"Open Dolphin and {SAID}", False, from_voice=True)["final"]
    watcher.join()
    assert final.endswith("Shall I send it?") and quick.done == ["launch_app"]
    assert quick.run_goal("yes", False, from_voice=True)["final"].startswith('Dry run: I would type "') and quick.done == ["launch_app", "paste_text", "hold_key"]
    watcher = during(lambda count: control_bus.answer_countdown(count["id"], "deaf"))
    quick.done.clear()
    quick.run_goal(SAID, False, from_voice=True)
    watcher.join()
    assert quick.run_goal("no", False)["final"] == "Okay, nothing was done."
    assert "nothing was done" in quick.run_goal("yes", False)["final"] and quick.done == []


@pytest.mark.parametrize("words,done", [(False, ["paste_text", "hold_key"]), (True, [])])
def test_steady_noise_does_not_block_it_but_a_television_leads_to_a_question(quick, words, done):
    def _talk(count):
        control_bus.answer_countdown(count["id"], "speaking")
        time.sleep(0.35)
        control_bus.answer_countdown(count["id"], "talking", until=time.time(), talked_over=words)

    watcher = during(_talk)
    final = quick.run_goal(SAID, False, from_voice=True)["final"]
    watcher.join()
    assert quick.done == done and final.endswith("Shall I send it?") == words


@pytest.mark.parametrize("seconds", [0.5, 3.0])  # 3 s are cut at 2.5 s
@pytest.mark.parametrize("words,asks", [("and now the weather in Phoenix", True), ("", False), ("yes", True)])
def test_when_a_cancel_may_have_been_talked_over(words, seconds, asks):
    out, into = os.pipe()
    mic = SimpleNamespace(stdout=os.fdopen(out, "rb"), kill=lambda: None, wait=lambda: None)
    judged = threading.Event()
    asr = SimpleNamespace(transcribe_pcm=lambda _pcm: judged.set() or SimpleNamespace(text=words, problem=""))
    token = control_bus.start_countdown("x", 9.0)
    listener = threading.Thread(target=sending.listen_for_cancel, args=(asr, lambda: mic, Segmenter, lambda: True))
    listener.start()
    loud = (np.sin(np.arange(int(16000 * seconds)) / 5) * 8000).astype("<i2").tobytes()
    writer = threading.Thread(target=lambda: os.write(into, loud + bytes(20000)))
    writer.start()
    assert judged.wait(3)
    writer.join()
    time.sleep(0.1)
    assert bool(control_bus.read_overlay()["countdown"].get("talked_over")) == asks
    control_bus.end_countdown(token)
    listener.join(timeout=2)
    os.close(into)


@pytest.mark.parametrize("from_voice", [True, False])
def test_a_terminal_asks_first(quick, from_voice):
    quick.front["now"] = KONSOLE
    final = quick.run_goal("Type ls -la and press enter", False, from_voice=from_voice)["final"]
    assert final == 'In a terminal, Enter runs "ls -la" as a command. Shall I run it?' and quick.done == []
    assert quick.run_goal("yes", False, from_voice=from_voice)["final"] == 'Dry run: I would type "ls -la" in Konsole, then press enter.'
    assert quick.run_goal("yes", False)["final"] == "I had not asked you anything, so nothing was done."
    quick.run_goal("Type ls -la and press enter", False)
    assert quick.run_goal("no", False)["final"] == "Okay, nothing was done."
    quick.done.clear()
    quick.run_goal("yes", False)
    assert quick.done == [] and not quick.seen


def test_a_yes_does_not_reach_another_terminal(quick, set_live, monkeypatch):
    set_live("true")
    monkeypatch.setattr(agent_daemon, "wrong_window", lambda _w: None)
    quick._wait_for_hands = lambda *_a: None
    quick.front["now"] = KONSOLE
    quick.run_goal("Type ls and press enter", True)
    quick.front["now"] = {**KONSOLE, "id": "3"}
    assert "Another window" in quick.run_goal("yes", True)["final"] and quick.done == []


def test_the_model_cannot_run_what_it_typed(quick):
    quick.front["now"] = KONSOLE
    quick.script(("hold_key", {"key": "h"}), ("paste_text", {"text": "htop", "window": "konsole"}), ("hold_key", {"key": "enter"}), "I ran htop.")
    final = quick.run_goal("write the command htop there and run it", False)["final"]
    assert final.endswith("Enter runs what was typed as a command. Shall I run it?") and quick.done == ["paste_text"]
    quick.script(("paste_text", {"text": "rm x", "window": "konsole", "press_enter": True}), "Done.")
    assert quick.run_goal("delete x in the terminal", False)["final"].endswith('runs "rm x" as a command. Shall I run it?')


@pytest.mark.parametrize("key,request_,want", [
    ("h", SAID, True), ("shift+H", "type Hello", True), ("enter", SAID, False), ("w", "hold w", False), ("w", "walk forward", False),
    ("ctrl+a", SAID, False), ("y", "type yes and press y", False), ("y", "type yes and press the y key", False),
])
def test_text_is_not_typed_key_by_key(key, request_, want):
    assert sending.typed_letter(key, request_) == want


@pytest.mark.parametrize("words,problem,want", [
    ("Cancel.", "", True), ("Council", "unclear", True), ("No, don't send that", "", True), ("mumble", "unclear", True), ("Top.", "", True), ("What?", "", True), ("Console", "", True), ("Yes.", "", False), ("", "No speech detected", False),
    ("And now the weather in Phoenix", "", False), ("and it was a long day at the office", "unclear", False),
])
def test_what_counts_as_cancel(words, problem, want):
    assert sending.is_cancel(SimpleNamespace(text=words, problem=problem)) == want


@pytest.mark.parametrize("words,cancelled", [("cancel", "voice"), ("nice weather in Phoenix today", None)])
def test_the_microphone_is_heard_during_the_countdown(words, cancelled):
    out, into = os.pipe()
    killed = []
    mic = SimpleNamespace(stdout=os.fdopen(out, "rb"), kill=lambda: killed.append(1), wait=lambda: None)
    asr = SimpleNamespace(transcribe_pcm=lambda _pcm: SimpleNamespace(text=words, problem=""))
    listener = threading.Thread(target=sending.listen_for_cancel, args=(asr, lambda: mic, Segmenter, lambda: True))
    listener.start()
    token = control_bus.start_countdown("I heard: x", 2.0)
    loud = (np.sin(np.arange(8000) / 5) * 8000).astype("<i2").tobytes()
    os.write(into, bytes(3200) + loud)

    def wait_for(what):
        limit = time.monotonic() + 3
        while not (count := control_bus.read_overlay().get("countdown") or {}).get(what) and time.monotonic() < limit:
            time.sleep(0.01)
        return count.get(what)

    assert wait_for("hearing") and wait_for("speaking")
    os.write(into, bytes(16000))
    if cancelled:
        assert wait_for("cancelled_by") == cancelled
    else:
        time.sleep(0.3)
        assert control_bus.read_overlay()["countdown"]["speaking"] is False
    assert control_bus.end_countdown(token) == cancelled
    listener.join(timeout=2)
    os.close(into)
    assert killed and not listener.is_alive()


@pytest.mark.parametrize("sound", [b"", bytes(64000)])
def test_a_dead_or_muted_microphone_is_told(sound):
    out, into = os.pipe()
    os.write(into, sound)
    os.close(into)
    mic = SimpleNamespace(stdout=os.fdopen(out, "rb"), kill=lambda: None, wait=lambda: None)
    token = control_bus.start_countdown("x", 2.0)
    sending.listen_for_cancel(None, lambda: mic, Segmenter, lambda: True)
    count = control_bus.read_overlay()["countdown"]
    assert count["deaf"] and not count.get("hearing")
    control_bus.end_countdown(token)


def test_a_word_cut_in_two_is_heard_whole():
    out, into = os.pipe()
    mic = SimpleNamespace(stdout=os.fdopen(out, "rb"), kill=lambda: None, wait=lambda: None)
    heard = []
    asr = SimpleNamespace(transcribe_pcm=lambda pcm: heard.append(len(pcm) / 16000) or SimpleNamespace(text="a long talk about something", problem=""))
    token = control_bus.start_countdown("x", 2.0)
    listener = threading.Thread(target=sending.listen_for_cancel, args=(asr, lambda: mic, Segmenter, lambda: True))
    listener.start()
    loud = (np.sin(np.arange(16000 * 3) / 5) * 8000).astype("<i2").tobytes()
    writer = threading.Thread(target=lambda: os.write(into, loud + bytes(20000)))
    writer.start()
    limit = time.monotonic() + 3
    while len(heard) < 2 and time.monotonic() < limit:
        time.sleep(0.01)
    control_bus.end_countdown(token)
    writer.join()
    listener.join(timeout=2)
    os.close(into)
    assert 2.4 <= heard[0] <= 2.6 and heard[1] >= 1.2  # 0.5 s that were left, and the last 0.8 s again


@pytest.mark.parametrize("words,want", [("", None), ("can", "voice"), ("and now the weather in Phoenix", "asks")])
def test_steady_noise_is_judged_when_the_time_is_up(monkeypatch, words, want):
    """The gate takes loud steady noise for speech without an end, which made every countdown twice as long."""
    monkeypatch.setattr(sending, "LAST_WORD_S", 0.2)
    out, into = os.pipe()
    mic = SimpleNamespace(stdout=os.fdopen(out, "rb"), kill=lambda: None, wait=lambda: None)
    asr = SimpleNamespace(transcribe_pcm=lambda _pcm: SimpleNamespace(text=words, problem=""))
    token = control_bus.start_countdown("x", 0.4)
    listener = threading.Thread(target=sending.listen_for_cancel, args=(asr, lambda: mic, Segmenter, lambda: True))
    listener.start()
    frame = (np.sin(np.arange(320) / 5) * 8000).astype("<i2").tobytes()
    started, count = time.monotonic(), {}
    while time.monotonic() - started < 2.0:
        os.write(into, frame)
        time.sleep(0.02)
        count = control_bus.read_overlay()["countdown"]
        if count.get("cancelled_by") or count.get("judged_at"):
            break
    assert 0.55 <= time.monotonic() - started < 1.4
    assert (count.get("cancelled_by") or ("asks" if count.get("talked_over") else None)) == want
    assert want == "voice" or count["judged_at"] == count["ends_at"] and count["speaking"]
    control_bus.end_countdown(token)
    listener.join(timeout=2)
    os.close(into)


@pytest.mark.parametrize("words,want", [
    ("Cancel.", True), ("Kanto", False), ("", True), ("Council.", True), ("Copy", False), ("Screenshot", False), ("Firefox", False), ("No, cancel that.", True), ("don't send it", True), ("Never mind", True), ("Stop", True),
    ("No, I meant goodbye", False), ("undo", False), ("cancel my subscription on Netflix", False), ("open Firefox", False),
])
def test_what_only_cancels_again(words, want):
    assert sending.only_cancels(words) == want


@pytest.mark.parametrize("text,problem,sent,said", [
    ("Kanto", "Unclear", False, "Cancelled. Nothing was typed. I didn't catch the rest."), ("Open Dolphin", "Unclear", False, "Cancelled. Nothing was typed. I didn't catch the rest."),
    ("Cancel.", "", False, "Cancelled. Nothing was typed."), ("Cancel", "Unclear", False, "Cancelled. Nothing was typed."), ("", "No speech detected", False, "Cancelled. Nothing was typed."),
    ("No, I meant goodbye.", "", True, None), ("Copy", "", True, None), ("No, I meant good buy maybe", "Unclear", False, "Unclear"),
])
def test_the_talk_key_cancels_without_asking_for_a_repeat(hotkeys, monkeypatch, tmp_path, text, problem, sent, said):  # noqa: F811
    monkeypatch.setattr(hotkey_daemon, "TAIL_S", 0.0)
    wav = tmp_path / "ptt.wav"
    wav.write_bytes(b"")
    toasts, asked, spoken = [], [], []
    monkeypatch.setattr(hotkey_daemon, "publish_toast", lambda message, **_kw: toasts.append(message))
    monkeypatch.setattr(hotkey_daemon, "send_daemon_request", lambda req, **_kw: spoken.append(req["cmd"]))
    hotkeys._dispatch_qwen4 = lambda goal, **_kw: asked.append(goal)
    hotkeys.asr = SimpleNamespace(is_loaded=True, transcribe_wav=lambda _p: Transcript(text, problem, seconds=1.0))
    hotkeys._ptt_active, hotkeys._ptt_cancelled = True, True
    hotkeys.recorder = SimpleNamespace(stop=lambda: (wav, 1.0))
    hotkeys._stop_ptt_and_transcribe()
    limit = time.monotonic() + 3
    while wav.exists() and time.monotonic() < limit:
        time.sleep(0.01)
    assert asked == ([text] if sent else [])
    assert said is None or toasts[-1] == said
    assert ("say" in spoken) == (said == "Unclear")


@pytest.mark.parametrize("goal,listens", [
    (SAID, True), ("No, I meant hi there.", True), ("not hello but goodbye", True), ("yes", True), ("open Dolphin", False), ("no, the other one", False),
])
def test_a_correction_is_listened_to_as_well(hotkeys, monkeypatch, goal, listens):  # noqa: F811
    monkeypatch.setattr(hotkey_daemon, "send_daemon_request", lambda *_a, **_kw: {})
    started = threading.Event()
    hotkeys._listen_for_cancel = started.set
    hotkeys._dispatch_qwen4(goal, source_label="Heard", from_voice=True)
    assert started.wait(0.5 if listens else 0.1) == listens


def test_an_older_listener_leaves_the_countdown_to_the_newer_one():
    token = control_bus.start_countdown("x", 2.0)
    sending.listen_for_cancel(None, lambda: pytest.fail("the microphone is the newer one's"), Segmenter, lambda: False)
    control_bus.end_countdown(token)


def test_keys_go_to_the_active_window_on_the_other_screen(quick, monkeypatch):
    monkeypatch.setattr(quick, "_front_window", lambda _w: {**KONSOLE, "active": False})
    assert quick.run_goal(SAID, False)["final"] == 'Dry run: I would type "hello" in Kate, then press enter.' and not quick.seen


def test_the_listener_gives_up_without_a_countdown():
    sending.listen_for_cancel(None, lambda: pytest.fail("the microphone must stay off"), Segmenter, lambda: False)


def test_the_bar_shows_the_countdown():
    count = {"id": "a", "text": "I heard: type hi", "ts": 100.0, "seconds": 2.0, "ends_at": 102.0, "dry_run": True}
    toast = {"message": "Type hi", "ts": 101.0, "expires_at": 130.0}
    view = look({"countdown": {**count, "hearing": True}, "toast": toast}, False, False, 101.0)
    assert (view.state, view.text, view.seconds, view.dry_run) == (COUNTDOWN, "I heard: type hi", 2.0, True)
    waiting = look({"countdown": count}, False, False, 101.0)
    assert (waiting.hint, waiting.seconds) == ("cancels", 0.0)  # the time starts when the microphone works
    assert look({"countdown": {**count, "hearing": True}}, False, False, 101.0).hint == 'cancels, or say "cancel"'
    assert look({"countdown": count}, True, False, 101.0).state == "stopped"
    assert look({"countdown": count}, False, False, 111.0).state == "idle"  # left behind
    assert ring(COUNTDOWN, 1.0, seconds=2.0).turn == 0.5 and not ring(COUNTDOWN, 2.5, seconds=2.0).moving


def test_trace_is_off_until_it_is_wanted(monkeypatch, tmp_path, quick):
    monkeypatch.setattr(trace, "SWITCH", tmp_path / "trace")
    monkeypatch.setattr(trace, "FILE", tmp_path / "trace.log")
    quick.run_goal("scroll down", False)
    assert not trace.FILE.exists()
    trace.switch(True)
    quick.run_goal("scroll down", False)
    assert "'scroll down'" in trace.FILE.read_text() and "-> scroll" in trace.FILE.read_text()
    assert trace.FILE.stat().st_mode & 0o777 == 0o600
    watcher = during(lambda _count: control_bus.cancel_countdown("key"))
    quick.run_goal(SAID, False, from_voice=True)
    watcher.join()
    assert f"[countdown] {SAID!r} into Kate: cancelled by key after" in trace.FILE.read_text()
    trace.switch(False)
    before = trace.FILE.read_text()
    quick.run_goal("scroll up", False)
    assert trace.FILE.read_text() == before
    trace.clear()
    assert not trace.FILE.exists()


WEB_APP = [{"id": "chrome-agimnkijcaahngcdmfeangaknmldooml-Default", "name": "YouTube"}]


@pytest.mark.parametrize("request_,want", [
    ("go to YouTube", "open https://www.youtube.com"), ("open YouTube", "open youtube"),
    ("open YouTube and search for cats", "open https://www.youtube.com/results?search_query=cats"),
    ("open Dolphin and go to youtube.com and search for cats", "open dolphin, then open https://www.youtube.com/results?search_query=cats"),
    ("open Chrome and open a new tab and scroll down", "switch to chrome, then press ctrl+t, then scroll down"), ("open a new tab", "press ctrl+t"),
])
def test_sites_that_are_apps_and_new_tabs(engine, monkeypatch, request_, want):  # noqa: F811
    monkeypatch.setattr(agent_daemon, "_scan_desktop_entries", lambda: WEB_APP)
    assert engine.run_goal(request_, False)["final"] == f"Dry run: I would {want}." and not engine.seen


class Device:
    def __init__(self, name, caps):
        self.name, self.caps = name, caps

    def capabilities(self):
        return self.caps

    def close(self):
        pass


def test_a_keyboard_is_no_mouse(monkeypatch):
    mouse = {e.EV_KEY: [e.BTN_LEFT], e.EV_REL: [e.REL_X]}
    touch = {e.EV_KEY: [e.BTN_TOUCH], e.EV_ABS: [(e.ABS_X, None)]}
    devices = {"a": Device("XWayKeyz (virtual) Keyboard", mouse), "b": Device("USB Mouse", mouse), "c": Device("Touchscreen", touch), "d": Device("waypilot-mouse", mouse)}
    monkeypatch.setattr(hands.evdev, "list_devices", lambda: list(devices))
    monkeypatch.setattr(hands.evdev, "InputDevice", devices.get)
    assert [d.name for d in hands._pointers()] == ["USB Mouse", "Touchscreen"]
    key = SimpleNamespace(read=lambda: [SimpleNamespace(type=e.EV_KEY, code=e.KEY_A, value=1)] * 5, close=lambda: None)
    watcher = hands.Hands(lambda: [key])
    watcher.watch()
    assert not watcher.busy()


def test_an_unread_count_does_not_ask_again():
    assert close_guard._lasting("(3) Inbox - Mail") == close_guard._lasting("(4) Inbox - Mail") != close_guard._lasting("(4) Sent - Mail")
    assert close_guard._lasting("report (1).pdf") != close_guard._lasting("report (2).pdf")


@pytest.mark.parametrize("request_,want", [
    ("open Dolphin, then go to youtube.com and search lo-fi music", "open dolphin, then open https://www.youtube.com/results?search_query=lo-fi+music"),
    ("open Chrome and search lo-fi music", "switch to chrome, then open https://www.google.com/search?q=lo-fi+music"),
    ("open Chrome and search chat history", "switch to chrome, then open https://www.google.com/search?q=chat+history"),
    ("search history of Rome on YouTube", "open https://www.youtube.com/results?search_query=history+of+rome"),
    ("search lo-fi music on YouTube", "open https://www.youtube.com/results?search_query=lo-fi+music"),
])
def test_search_without_for(engine, request_, want):  # noqa: F811
    assert engine.run_goal(request_, False)["final"] == f"Dry run: I would {want}." and not engine.seen


@pytest.mark.parametrize("request_", [
    "search the page", "search this", "search downloads for the invoice", "search bar", "search button", "search in Firefox", "search my files", "search YouTube", "search it", "search for", "search downloads", "search history", "search photos", "search desktop", "search mail from Bob", "search my browser history", "search recent downloads",
])
def test_searches_that_are_not_for_the_web(request_):
    assert quick_commands.act_call(request_, {"cls": "google-chrome", "caption": ""}) is None


def test_what_worked_and_what_did_not(engine):  # noqa: F811
    engine.script("I see the search box.", "I see the search box.", "I see the search box.")
    final = engine.run_goal("open Dolphin, then go to youtube.com and delete the old playlist", False)["final"]
    assert final == 'Dry run: I would open dolphin. I did not do this part: "go to youtube.com and delete the old playlist". Please try it again.'
    assert action_check.after_others("Nothing was done. Which one do you mean?", "click OK") == 'I have not done this part: "click OK". Which one do you mean?'
    assert action_check.after_others("Pressed enter.", "press enter") == "Pressed enter."


@pytest.mark.parametrize("text,want", [
    ("See https://www.youtube.com/results?search_query=a+b, then rest.", "See youtube.com, then rest."), ("Go to http://github.com", "Go to github.com"),
    ("(https://a.org/x).", "(a.org)."),
])
def test_links_are_read_as_the_name_of_the_site(text, want):
    assert voice_tts._clean_for_speech(text) == want


@pytest.mark.parametrize("cls,want", [
    ("com.anthropic.Claude", "Claude"), ("org.kde.konsole", "Konsole"), ("google-chrome", "Google Chrome"), ("systemsettings", "System Settings"),
    ("chrome-agimnkijcaahngcdmfeangaknmldooml-Default", "a web app"), ("notes.txt - Kate", "notes.txt - Kate"), ("", ""),
])
def test_app_names(cls, want):
    assert desktop_ops.app_name(cls) == want


@pytest.mark.parametrize("said,want", [
    ("No, I'm at Firefox.", "open Firefox"), ("No I’m at Firefox", "open Firefox"), ("No, I mean Firefox", "open Firefox"), ("No, I'm at home", ""),
    ("I'm at Firefox", ""), ("Sorry, I'm at dinner", ""), ("No, I'm at dinner", ""), ("Sorry, no, I'm at Firefox", "open Firefox"), ("No, I'm at the office", ""), ("No, I'm fine", ""),
])
def test_a_misheard_correction(said, want):
    assert corrections.rewrite(said, "open Chrome") == want
    assert corrections.rewrite("no, I meant jazz", "search lo-fi music") == "search jazz"
