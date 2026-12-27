"""Frame publishing rules of the capture daemon, with GStreamer and GLib replaced by stand-ins."""
from __future__ import annotations

import importlib
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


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
    d.stream_info = {"source_type": 1, "position": [2560, 165]}
    d.meta = lambda: json.loads(mod.META_PATH.read_text())
    yield d
    sys.modules.pop("waypilot.pipewire_capture_daemon", None)


def sink(byte):
    sample = MagicMock()
    sample.get_caps().get_structure().get_value.side_effect = {"width": 4, "height": 2}.get
    sample.get_buffer().map.return_value = (True, SimpleNamespace(data=bytes([byte]) * 24))
    return SimpleNamespace(emit=lambda _name: sample)


def shown(d):
    return open(d.meta()["raw_path"], "rb").read()[0]


def test_last_frame_before_the_screen_goes_still_is_published(daemon):
    daemon._on_sample(sink(1))
    daemon._on_sample(sink(2))  # within the FPS limit
    assert shown(daemon) == 1
    time.sleep(0.12)
    daemon._flush_pending()
    assert shown(daemon) == 2


def test_still_screen_stays_current(daemon):
    daemon._heartbeat()  # nothing captured yet: must not publish
    daemon._on_sample(sink(1))
    first = daemon.meta()
    time.sleep(0.02)
    daemon._heartbeat()
    now = daemon.meta()
    assert now["ts"] > first["ts"] and now["frame_ts"] == first["frame_ts"]
    assert now["position"] == [2560, 165] and now["stride"] == 12


def test_lost_stream_exits_with_an_error_so_systemd_restarts_it(daemon):
    daemon._on_stream_lost(None, None)
    assert daemon.exit_code == 1
