"""Frame publishing rules of the capture daemon, with GStreamer and GLib replaced by stand-ins."""
from __future__ import annotations

import importlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from waypilot import control_bus
from waypilot.screen_layout import Output


@pytest.fixture
def daemon(monkeypatch, tmp_path):
    repo = SimpleNamespace(Gio=MagicMock(), GLib=MagicMock(), Gst=MagicMock())
    monkeypatch.setitem(sys.modules, "gi", MagicMock(repository=repo))
    monkeypatch.setitem(sys.modules, "gi.repository", repo)
    monkeypatch.delitem(sys.modules, "waypilot.pipewire_capture_daemon", raising=False)
    mod = importlib.import_module("waypilot.pipewire_capture_daemon")
    monkeypatch.setattr(mod, "SHM_DIR", tmp_path)
    monkeypatch.setattr(mod, "META_PATH", tmp_path / "waypilot-frame.json")
    d = mod.PortalScreenCastDaemon(max_fps=10)
    monkeypatch.setattr(mod, "CHOICE_PATH", tmp_path / "choice.json")
    monkeypatch.setattr(mod, "get_outputs", lambda: [Output("HDMI-A-1", 0, 0, 2, 1, 1.0), Output("eDP-1", 2560, 165, 4, 2, 1.0)])
    d.streams = [mod.Stream({"source_type": 1, "position": [2560, 165]}), mod.Stream({"source_type": 1, "position": [0, 0]})]
    d.watched = d.streams[0]
    d.choice = mod.CHOICE_PATH
    d.mod = mod
    d.converted = []
    d._rgb.convert = lambda sample: d.converted.append(sample) or sample
    for st in d.streams:
        st.pipeline = MagicMock()
    d.meta = lambda: json.loads(mod.META_PATH.read_text())
    yield d
    sys.modules.pop("waypilot.pipewire_capture_daemon", None)


def sink(byte, width=4, height=2):
    sample = MagicMock()
    sample.get_caps().get_structure().get_value.side_effect = {"width": width, "height": height}.get
    sample.get_buffer().map.return_value = (True, SimpleNamespace(data=bytes([byte]) * 24))
    return SimpleNamespace(emit=lambda _name: sample)


def shown(d):
    return open(d.meta()["raw_path"], "rb").read()[0]


def test_last_frame_before_the_screen_goes_still_is_published(daemon):
    daemon._on_sample(sink(1), daemon.streams[0])
    daemon._on_sample(sink(2), daemon.streams[0])  # within the FPS limit
    assert shown(daemon) == 1
    time.sleep(0.12)
    daemon._tick()
    assert shown(daemon) == 2


def test_still_screen_stays_current(daemon):
    daemon._heartbeat()  # nothing captured yet: must not publish
    daemon._on_sample(sink(1), daemon.streams[0])
    first = daemon.meta()
    time.sleep(0.02)
    daemon._heartbeat()
    now = daemon.meta()
    assert now["ts"] > first["ts"] and now["frame_ts"] == first["frame_ts"]
    assert now["position"] == [2560, 165] and now["stride"] == 12
    assert now["monitor"] == "eDP-1"


def test_lost_stream_exits_with_an_error_so_systemd_restarts_it(daemon):
    daemon._on_stream_lost(None, None)
    assert daemon.exit_code == 1


def test_switches_monitor_even_if_the_other_screen_is_still(daemon):
    daemon._on_sample(sink(1), daemon.streams[0])
    daemon.choice.write_text('{"monitor": "HDMI-A-1"}')
    daemon._tick()  # the other stream has not started yet
    assert daemon.meta()["monitor"] == "eDP-1"
    daemon._on_sample(sink(7), daemon.streams[1])
    assert shown(daemon) == 1  # not watched yet, so not published
    daemon._tick()
    assert (daemon.meta()["monitor"], shown(daemon)) == ("HDMI-A-1", 7)
    assert daemon.meta()["monitors"] == ["eDP-1", "HDMI-A-1"]


def test_full_workspace_is_ignored_when_monitors_are_shared_too(daemon):
    workspace = daemon.mod.Stream({"source_type": 1}, pipeline=MagicMock())
    daemon.streams.insert(0, workspace)
    daemon.watched = workspace
    daemon._on_sample(sink(9, 40, 20), workspace)
    daemon._on_sample(sink(1), daemon.streams[1])
    daemon._tick()
    assert workspace in daemon.streams  # one stream has not started yet
    daemon._on_sample(sink(7, 2, 1), daemon.streams[2])
    daemon._tick()
    assert workspace not in daemon.streams
    workspace.pipeline.set_state.assert_called_once()
    assert (daemon.meta()["monitor"], shown(daemon)) == ("eDP-1", 1)
    daemon._heartbeat()
    assert daemon.meta()["monitors"] == ["eDP-1", "HDMI-A-1"]


@pytest.mark.parametrize("size,pos,said", [
    ((40, 20), None, "the full workspace"), ((4, 2), (2560, 165), "only eDP-1"),
])
def test_incomplete_sharing_is_explained_once(daemon, size, pos, said):
    stream = daemon.mod.Stream({"source_type": 1, "position": pos}, pipeline=MagicMock())
    daemon.streams, daemon.watched, daemon._asked = [stream], stream, True
    daemon._on_sample(sink(1, *size), stream)
    daemon._tick()
    assert said in control_bus.read_overlay()["toast"]["message"]
    control_bus.publish_toast("later")
    daemon._tick()
    assert control_bus.read_overlay()["toast"]["message"] == "later"


def test_unknown_stream_is_looked_up_once(daemon, monkeypatch):
    lookups = []
    monkeypatch.setattr(daemon.mod, "find_output", lambda *a: lookups.append(a))
    for _ in range(5):
        daemon._on_sample(sink(1, 40, 20), daemon.streams[0])
    assert len(lookups) == 1


def test_only_published_frames_are_converted(daemon):
    watched, other = daemon.streams
    daemon._on_sample(sink(1), watched)
    for n in range(5):
        daemon._on_sample(sink(n, 2, 1), other)
        daemon._on_sample(sink(n), watched)  # within the FPS limit
    assert len(daemon.converted) == 1
    daemon.choice.write_text(json.dumps({"monitor": "HDMI-A-1"}))
    daemon._tick()
    assert len(daemon.converted) == 2 and shown(daemon) == 4


def test_failed_conversion_keeps_the_previous_frame(daemon):
    daemon._on_sample(sink(1), daemon.streams[0])
    daemon._rgb.convert = lambda _sample: None
    daemon.last_write_ts = 0.0
    daemon._on_sample(sink(2), daemon.streams[0])
    assert shown(daemon) == 1


def test_a_moving_bar_does_not_make_new_frames(daemon):
    """KDE sends the same picture again when only the overlay moved, which is hidden from capture."""
    control_bus.publish_toast("Open Downloads", duration_s=30.0)
    watched = daemon.streams[0]

    def frame(byte):
        daemon.last_write_ts = 0.0
        daemon._on_sample(sink(byte), watched)
        return daemon.meta()["seq"]

    first = frame(1)
    published = watched.latest
    assert frame(1) == first and len(daemon.converted) == 1
    assert watched.latest is published  # KWin gets its buffer back
    assert frame(2) == first + 1 and shown(daemon) == 2
    assert frame(1) == first + 2 and shown(daemon) == 1


def test_the_other_monitor_is_shown_even_if_it_looks_the_same(daemon):
    control_bus.publish_toast("Look at the other screen", duration_s=30.0)
    one, two = daemon.streams
    for st in (one, two, one):
        daemon.watched, daemon.last_write_ts = st, 0.0
        daemon._on_sample(sink(1), st)
    assert daemon.meta()["seq"] == 3


def test_frames_are_compared_only_while_the_bar_may_move(daemon):
    daemon._raw_picture = MagicMock(return_value=b"")
    daemon._on_sample(sink(1), daemon.streams[0])
    daemon._raw_picture.assert_not_called()


def test_both_pixel_buffers_and_metadata_are_private(daemon):
    paths = set()
    for i in (1, 2):
        daemon._publish_sample(sink(i).emit("pull-sample"))
        paths.add(daemon.meta()["raw_path"])
    assert len(paths) == 2
    for path in [daemon.mod.META_PATH, *map(Path, paths)]:
        assert path.stat().st_mode & 0o777 == 0o600
