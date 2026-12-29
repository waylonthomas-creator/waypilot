"""Use synthetic data and exercise the same writers used by the daemons."""
import io
import json
import os
import stat
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from test_action_check import engine  # noqa: F401
from waypilot import agent_daemon, cli, control_bus, memory_store, timeline, typed_command, voice_tts
from waypilot.private_files import atomic_binary, private_stream, private_text
from waypilot.ring_buffer import DebugRingBuffer


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_private_from_first_write_and_failed_update_is_discarded(tmp_path):
    path = tmp_path / "payload"
    old = os.umask(0)
    try:
        private_text(path, "original")
        with pytest.raises(RuntimeError), atomic_binary(path) as out:
            assert stat.S_IMODE(os.fstat(out.fileno()).st_mode) == 0o600
            out.write(b"incomplete")
            raise RuntimeError("interrupted")
        assert path.read_text() == "original"
        assert mode(path) == 0o600
        assert list(tmp_path.iterdir()) == [path]
    finally:
        os.umask(old)


@pytest.mark.parametrize("append", [True, False])
def test_shared_files_are_private_before_reuse(tmp_path, append):
    path = tmp_path / "reused"
    path.write_bytes(b"old data")
    path.chmod(0o644)
    with private_stream(path, append=append) as out:
        assert mode(path) == 0o600
        out.write(b"new")
    assert path.read_bytes() == (b"old datanew" if append else b"new")


@pytest.mark.parametrize("kind", ["symlink", "hardlink"])
def test_never_truncate_a_linked_target(tmp_path, kind):
    original = tmp_path / "original"
    original.write_text("keep")
    alias = tmp_path / "alias"
    if kind == "symlink":
        alias.symlink_to(original)
    else:
        alias.hardlink_to(original)
    with pytest.raises(OSError), private_stream(alias, append=False):
        pytest.fail("should reject the link")
    assert original.read_text() == "keep"


def test_overlay_control_memory_and_timing_are_private(tmp_path, monkeypatch):
    monkeypatch.setattr(memory_store, "MEMORY_PATH", tmp_path / "facts.json")
    monkeypatch.setattr(timeline, "PATH", tmp_path / "timeline")
    memory_store.remember_fact("test", "sample")
    control_bus.set_emergency_stop(True)
    timeline.note("u1", "done")
    for path in [control_bus.OVERLAY_PATH, control_bus.OVERLAY_PATH.with_suffix(".lock"),
                 control_bus.CONTROL_PATH, memory_store.MEMORY_PATH, timeline.PATH]:
        assert mode(path) == 0o600


def test_routine_logs_exclude_the_entire_conversation(engine, tmp_path, monkeypatch):  # noqa: F811
    last, history = tmp_path / "last.log", tmp_path / "history.log"
    monkeypatch.setattr(agent_daemon, "LOG_FILE", last)
    monkeypatch.setattr(agent_daemon, "HISTORY_LOG_FILE", history)
    monkeypatch.setattr(agent_daemon, "HISTORY_LOG_MAX_BYTES", 1)
    monkeypatch.setattr(agent_daemon, "read_clipboard", lambda **kw: {"text": "SECRET_CLIP"})
    monkeypatch.setattr(agent_daemon, "format_memory_context", lambda: "SECRET_MEMORY")
    for _ in range(2):
        engine.script({"tool": "read_clipboard", "args": {"hint": "SECRET_ARG"}}, "SECRET_REPLY")
        result = engine.run_goal("What is on the clipboard SECRET_QUESTION?", False)
        assert result["final"] == "SECRET_REPLY"
        assert "SECRET_CLIP" in result["log"]
    for path in [last, history, history.with_suffix(".log.1")]:
        assert mode(path) == 0o600
        assert "SECRET_" not in path.read_text()
        assert json.loads(path.read_text())["turns"] == 2


def test_fallback_uses_private_stdin(monkeypatch):
    goal = "confidential 仮"
    def launch(args, **kw):
        assert goal not in args
        assert args[-1] == "-"
        assert os.read(kw["stdin"], 100).decode() == goal
        assert kw["stdout"] == typed_command.subprocess.DEVNULL
    monkeypatch.setattr(typed_command.subprocess, "Popen", launch)
    typed_command.spawn_ask(goal, False)
    send = MagicMock(return_value={"ok": True})
    monkeypatch.setattr(agent_daemon, "send_daemon_request", send)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(goal.encode())))
    args = SimpleNamespace(goal="-", execute=False, no_daemon=False, model=None, max_turns=None)
    assert cli.cmd_ask(args) == 0
    assert send.call_args.args[0]["goal"] == goal


def test_speech_file_disappears_after_playback(tmp_path, monkeypatch):
    audio = tmp_path / "audio"
    audio.mkdir()
    monkeypatch.setattr(voice_tts, "SHM_WAV", audio / "shared.wav")
    tts = voice_tts.LocalVoiceTTS()
    def silence(text, wav):
        wav.setparams((1, 2, 16000, 0, "NONE", ""))
        wav.writeframes(bytes(32))
    tts._voice = SimpleNamespace(synthesize_wav=silence)
    monkeypatch.setattr(tts, "_player_cmd", lambda path: ["fake", path])
    seen = []
    def player(args, **kw):
        assert control_bus.speech_active(control_bus.read_overlay())
        seen.append((args[1], mode(args[1])))
        return MagicMock()
    monkeypatch.setattr(voice_tts.subprocess, "Popen", player)
    tts.speak_async("example")
    deadline = time.monotonic() + 3
    while (not seen or list(audio.iterdir())) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert seen and seen[0][1] == 0o600
    assert not list(audio.iterdir())


def test_bundles_cannot_overlap_or_expose_their_contents(tmp_path):
    ring = DebugRingBuffer()
    a = ring.dump_repro_bundle(tmp_path)
    b = ring.dump_repro_bundle(tmp_path)
    assert a != b
    assert mode(a) == mode(b) == 0o700
