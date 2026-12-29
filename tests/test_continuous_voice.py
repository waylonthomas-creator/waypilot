"""Exercise the toggle with a pipe instead of a microphone and no desktop or model server."""
from __future__ import annotations

import os
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
from evdev import ecodes as e

from test_reliability import hotkeys, wait_until  # noqa: F401
from waypilot import config, continuous_voice as cv, control_bus as bus, hotkey_daemon
from waypilot.bar_view import look, may_move
from waypilot.voice_asr import Transcript

SILENCE = bytes(cv.FRAME * 2)
SPEECH = (np.arange(cv.FRAME, dtype="<i2") % 2 * 4000 - 2000).astype("<i2").tobytes()
UTTERANCE = SPEECH * 10 + SILENCE * cv.QUIET_FRAMES


@pytest.mark.parametrize("value,expected", [('"toggle"', 'toggle'), ('"hold"', 'hold'), ('true', 'hold'), ('"unknown"', 'hold')])
def test_toggle_is_opt_in(tmp_path, value, expected):
    path = tmp_path / "test.toml"
    assert config.load_config(path).voice.shortcut_mode == "hold"
    path.write_text(f"[voice]\nshortcut_mode={value}\n")
    cfg = config.load_config(path)
    assert cfg.voice.shortcut_mode == expected
    assert f'shortcut_mode = "{expected}"' in cfg.to_toml()


def test_quiet_minute_and_short_noise_do_not_trigger_asr():
    gate = cv.Segmenter()
    for frame in [SILENCE] * 3000 + [SPEECH] * 2 + [SILENCE] * 30:
        assert gate.feed(frame) is None
    assert len(gate.lead) <= 16 and not gate.frames
    assert not any(gate.feed(SPEECH) for _ in range(10))
    assert not any(gate.feed(SILENCE) for _ in range(cv.QUIET_FRAMES - 1))
    clip = gate.feed(SILENCE)
    assert clip.endswith(UTTERANCE) and clip.startswith(SILENCE)


def test_long_noise_is_discarded_including_tail():
    gate = cv.Segmenter()
    for _ in range(cv.MAX_FRAMES * 3):
        assert gate.feed(SPEECH) is None
        assert len(gate.frames) <= cv.MAX_FRAMES
    for _ in range(cv.QUIET_FRAMES):
        assert gate.feed(SILENCE) is None
    assert not gate.overflow


def test_followup_expires_but_listener_does_not():
    preview = cv.Preview()
    assert preview.describe("Volume thirty.", 0) == "Volume 30%"
    assert preview.describe("A little lower.", 3) == "Volume -5 points"
    assert not preview.describe("a bit higher", 12)
    assert preview.describe("Open Konsole", 72) == "Open Konsole"
    assert preview.describe("never mind", 73) == "Cancelled"
    for words in ("I told him to open Chrome", "delete everything", "yes", "type private words"):
        assert not preview.describe(words, 73)


def test_hud_keeps_mute_available_alongside_other_messages():
    bus.microphone_status("a", "Preview · Listening")
    now = time.time()
    overlay = bus.read_overlay()
    assert look(overlay, False, False, now).mic_session == "a"
    assert not may_move(overlay, now)
    assert not look(overlay, False, False, now + 5).mic_session
    bus.publish_toast("An unrelated answer", level="ok")
    assert look(bus.read_overlay(), False, False, now).text == "An unrelated answer"
    assert look(bus.read_overlay(), False, True, now).mic_session == "a"
    bus.microphone_ack("a", mute=True)
    bus.microphone_status("a", "Preview · Listening")
    assert bus.read_overlay()["mic"]["mute"]
    bus.microphone_status("b", "Starting")
    bus.microphone_ack("a", mute=True)
    bus.microphone_status("a", "")
    assert bus.read_overlay()["mic"]["session"] == "b" and "mute" not in bus.read_overlay()["mic"]


def test_key_release_and_auto_repeat_do_not_toggle(hotkeys, monkeypatch):  # noqa: F811
    monkeypatch.setattr(hotkey_daemon._CFG.voice, "shortcut_mode", "toggle")
    hotkeys._toggle_listening = MagicMock()
    hotkeys.play([(e.KEY_LEFTMETA, 1, 0), (e.KEY_LEFTALT, 1, 0), (e.KEY_V, 1, 0)],
                 [(e.KEY_V, 2, 0.1), (e.KEY_V, 1, 0.2), (e.KEY_V, 0, 0.3)],
                 [(e.KEY_V, 1, 1), (e.KEY_V, 0, 1.1)])
    assert hotkeys._toggle_listening.call_count == 2
    hotkeys.recorder.start.assert_not_called()
    hotkeys.recorder.stop.assert_not_called()


def test_toggle_off_is_immediate_and_ptt_cannot_overlap(hotkeys, monkeypatch):  # noqa: F811
    make = MagicMock()
    monkeypatch.setattr(hotkey_daemon, "Listener", make)
    hotkeys._toggle_listening()
    make.return_value.thread.start.assert_called_once()
    hotkeys._start_ptt()
    hotkeys.recorder.start.assert_not_called()
    hotkeys._toggle_listening()
    make.return_value.stop.set.assert_called_once()
    assert make.call_count == 1
    make.return_value.thread.is_alive.return_value = False
    bus.set_emergency_stop(True)
    hotkeys._toggle_listening()
    assert make.call_count == 1


@pytest.fixture
def listener():
    rd, wr = os.pipe()
    proc = MagicMock()
    proc.stdout = os.fdopen(rd, "rb", buffering=0)
    proc.poll.return_value = None
    record = MagicMock(return_value=proc)
    asr = MagicMock()
    session = cv.Listener(asr, "synthetic", record)
    session.thread.start()
    try:
        wait_until(lambda: "mic" in bus.read_overlay())
        record.assert_not_called()
        bus.microphone_ack(session.session)
        wait_until(lambda: record.called)
        os.write(wr, SILENCE)
        wait_until(lambda: bus.read_overlay()["mic"]["message"] == "Preview · Listening")
        yield SimpleNamespace(session=session, proc=proc, wr=wr, asr=asr, record=record)
    finally:
        session.stop.set()
        session.thread.join(2)
        os.close(wr)
        assert not session.thread.is_alive()
        assert proc.stdout.closed
        assert "mic" not in bus.read_overlay()


def test_multiple_commands_and_spoken_mute(listener):
    listener.asr.transcribe_pcm.side_effect = [
        Transcript(text="Volume 30."), Transcript(text="A bit lower."), Transcript(text="Stop listening.")]
    for expected in ("Volume 30%", "Volume -5 points"):
        os.write(listener.wr, UTTERANCE)
        wait_until(lambda: expected in bus.read_overlay()["mic"]["message"])
    os.write(listener.wr, UTTERANCE)
    listener.session.thread.join(2)
    assert not listener.session.thread.is_alive()
    listener.proc.terminate.assert_called_once()
    listener.record.assert_called_once_with("synthetic")


@pytest.mark.parametrize("reason", ["mute", "stop", "overlay_gone", "stale_ack"])
def test_shutdown_during_slow_inference_discards_answer(listener, reason):
    release, done = threading.Event(), threading.Event()

    def slow(audio):
        release.wait(3)
        done.set()
        return Transcript(text="Open Chrome")

    listener.asr.transcribe_pcm.side_effect = slow
    os.write(listener.wr, UTTERANCE)
    wait_until(lambda: listener.asr.transcribe_pcm.called)
    try:
        if reason == "mute":
            bus.microphone_ack(listener.session.session, mute=True)
        elif reason == "stop":
            bus.set_emergency_stop(True)
        elif reason == "overlay_gone":
            bus.OVERLAY_PATH.unlink()
        else:
            with bus._edit_overlay() as state:
                state["mic"]["visible_at"] -= 5
        listener.session.thread.join(1)
        assert not listener.session.thread.is_alive()
        listener.proc.terminate.assert_called_once()
    finally:
        release.set()
    assert done.wait(1)
    assert "mic" not in bus.read_overlay()
    assert listener.session.result.empty()


def test_invalid_audio_does_not_surface_a_transcript(listener):
    listener.asr.transcribe_pcm.return_value = Transcript(text="secret", problem="no speech")
    os.write(listener.wr, UTTERANCE)
    wait_until(lambda: listener.asr.transcribe_pcm.called)
    listener.asr.transcribe_pcm.return_value = Transcript(text="Open Chrome")
    os.write(listener.wr, UTTERANCE)
    wait_until(lambda: "Open Chrome" in bus.read_overlay()["mic"]["message"])
    assert "secret" not in bus.OVERLAY_PATH.read_text()


def test_mute_during_startup_never_opens_input():
    record = MagicMock()
    session = cv.Listener(MagicMock(), "", record)
    session.result.put((0, 0.0, "unconsumed private speech"))
    session.thread.start()
    wait_until(lambda: "mic" in bus.read_overlay())
    bus.microphone_ack(session.session, mute=True)
    session.thread.join(1)
    assert not session.thread.is_alive()
    record.assert_not_called()
    assert session.result.empty()
    assert "mic" not in bus.read_overlay()


def test_broken_microphone_stops_and_shows_generic_error():
    record = MagicMock(side_effect=OSError("private detail"))
    session = cv.Listener(MagicMock(), "", record)
    session.thread.start()
    wait_until(lambda: "mic" in bus.read_overlay())
    bus.microphone_ack(session.session)
    session.thread.join(1)
    assert "mic" not in bus.read_overlay()
    toast = bus.read_overlay()["toast"]
    assert toast["level"] == "danger" and "private detail" not in toast["message"]


def test_capture_stops_after_suspend(listener, monkeypatch):
    original = time.clock_gettime
    monkeypatch.setattr(cv.time, "clock_gettime", lambda clock: original(clock) + 30)
    listener.session.thread.join(1)
    assert not listener.session.thread.is_alive()
    listener.proc.terminate.assert_called_once()


def test_toggle_waits_for_ptt_recorder_shutdown(hotkeys, monkeypatch):  # noqa: F811
    make = MagicMock()
    monkeypatch.setattr(hotkey_daemon, "Listener", make)
    hotkeys._ptt_closing.set()
    hotkeys._toggle_listening()
    make.assert_not_called()


def test_playback_discards_echo_and_holds_off_after_the_last_player(listener):
    with bus.speech_playback():
        with bus.speech_playback():
            wait_until(lambda: "Paused" in bus.read_overlay()["mic"]["message"])
            os.write(listener.wr, UTTERANCE)
        assert bus.speech_active(bus.read_overlay())
        time.sleep(0.1)
    os.write(listener.wr, UTTERANCE)
    wait_until(lambda: "Listening" in bus.read_overlay()["mic"]["message"])
    listener.asr.transcribe_pcm.assert_not_called()
    listener.asr.transcribe_pcm.return_value = Transcript(text="Open Chrome")
    os.write(listener.wr, UTTERANCE)
    wait_until(lambda: "Open Chrome" in bus.read_overlay()["mic"]["message"])


def test_interruption_hides_stale_results_and_drops_pending_audio(listener, monkeypatch):
    release = threading.Event()
    seen = []
    publish = cv.microphone_status

    def observe(session, text):
        seen.append(text)
        publish(session, text)

    def recognize(audio):
        if listener.asr.transcribe_pcm.call_count == 1:
            release.wait(2)
            return Transcript(text="Open Chrome")
        return Transcript(text="Stop")

    monkeypatch.setattr(cv, "microphone_status", observe)
    listener.asr.transcribe_pcm.side_effect = recognize
    os.write(listener.wr, UTTERANCE)
    wait_until(lambda: listener.asr.transcribe_pcm.called)
    try:
        os.write(listener.wr, UTTERANCE)
        wait_until(lambda: listener.session.pending.full())
        os.write(listener.wr, UTTERANCE)
        wait_until(lambda: listener.session.sequence == 3)
    finally:
        release.set()
    wait_until(lambda: "Cancelled" in bus.read_overlay()["mic"]["message"])
    assert listener.session.thread.is_alive()
    assert not any("Chrome" in s for s in seen)
    assert listener.asr.transcribe_pcm.call_count == 2


def test_rejected_audio_keeps_the_previous_subject(listener):
    listener.asr.transcribe_pcm.side_effect = [
        Transcript(text="Volume 30"), Transcript(text="brightness 90", confidence=-0.61),
        Transcript(text="a little lower")]
    for want in ("Volume 30%", "Listening", "Volume -5 points"):
        os.write(listener.wr, UTTERANCE)
        wait_until(lambda: want in bus.read_overlay()["mic"]["message"])


def test_interrupted_subject_change_does_not_redirect_followup(listener, monkeypatch):
    release = threading.Event()
    results = []
    describe = cv.Preview.describe

    def observe(self, words, now):
        results.append(describe(self, words, now))
        return results[-1]

    def recognize(audio):
        if listener.asr.transcribe_pcm.call_count == 1:
            return Transcript(text="Volume 30")
        if listener.asr.transcribe_pcm.call_count == 2:
            release.wait(2)
            return Transcript(text="Brightness 60")
        return Transcript(text="a little lower")

    monkeypatch.setattr(cv.Preview, "describe", observe)
    listener.asr.transcribe_pcm.side_effect = recognize
    os.write(listener.wr, UTTERANCE)
    wait_until(lambda: "Volume 30%" in bus.read_overlay()["mic"]["message"])
    os.write(listener.wr, UTTERANCE)
    wait_until(lambda: listener.asr.transcribe_pcm.call_count == 2)
    try:
        os.write(listener.wr, UTTERANCE)
        wait_until(lambda: listener.session.sequence == 3)
    finally:
        release.set()
    wait_until(lambda: len(results) == 2)
    assert results == ["Volume 30%", ""]
