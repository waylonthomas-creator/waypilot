"""The overlay: what the bar shows, and when the drawing changes (GTK replaced by stand-ins)."""
from __future__ import annotations

import array
import importlib
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from waypilot import action_check, control_bus
from waypilot.bar_view import Ring, View, VoiceMeter, answer_seconds, look, ring, yes_label


def make_app(monkeypatch):
    gtk = MagicMock()
    gtk.Application = type("Application", (), {"__init__": lambda self, **_k: None})
    repo = SimpleNamespace(Gdk=MagicMock(), GLib=MagicMock(), Gtk=gtk, Gtk4LayerShell=MagicMock(), Pango=MagicMock())
    for name, mod in {"gi": MagicMock(repository=repo), "gi.repository": repo, "cairo": MagicMock()}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "waypilot.overlay_hud", raising=False)
    app = importlib.import_module("waypilot.overlay_hud").SkydiveOverlayApp()
    sys.modules.pop("waypilot.overlay_hud", None)
    return app


def test_redraws_only_on_change(monkeypatch):
    app = make_app(monkeypatch)

    def tick(now, **state):
        app._state = {"now": now, "estop": False, "reticle": None, "dev_boxes": None,
                      "dev_boxes_hidden_until": 0.0, **state}
        return app._needs_redraw()

    assert tick(100) and not tick(101)
    click = {"expires_at": 111.0}
    assert tick(110, reticle=click) and tick(110.1, reticle=click)  # the click marker is animated
    assert tick(112, reticle=click) and not tick(113, reticle=click)  # it expired and must disappear
    boxes = {"expires_at": 130.0, "items": []}
    assert tick(120, dev_boxes=boxes) and not tick(121, dev_boxes=boxes)
    assert tick(129, dev_boxes=boxes) and tick(129.1, dev_boxes=boxes)  # fading out


def bar(now_offset=0.0, stopped=False, typing=False, dismissed=0.0):
    state = control_bus.read_overlay()
    shown = (state.get("toast") or {}).get("ts", 0.0)
    return look(state, stopped, typing, shown + now_offset, dismissed)


def test_nothing_is_on_screen_while_idle():
    assert bar() == View()
    control_bus.publish_toast("Done", level="ok", duration_s=6.0)
    assert bar(5.9).state == "answer" and bar(6.1) == View()


@pytest.mark.parametrize("level,kind,state,stays", [
    ("info", "", "working", False), ("ok", "", "answer", False), ("info", "listening", "listening", False),
    ("danger", "", "problem", True), ("ok", "question", "question", True),
])
def test_kinds_of_message(level, kind, state, stays):
    control_bus.publish_toast("one\ntwo", level=level, kind=kind, duration_s=3.0, dry_run=True)
    view = bar(1.0)
    assert (view.state, view.text, view.dry_run) == (state, "one two", True)
    assert (bar(3600.0).state == state) is stays
    assert bar(1.0, dismissed=view.message_id).state == ("idle" if stays else state)


def test_emergency_stop_beats_messages_but_not_typing():
    control_bus.publish_toast("Shall I close it?", kind="question")
    assert bar(stopped=True).state == "stopped" and not bar(stopped=True).yes_label
    assert bar(stopped=True, typing=True) == View("typing", stopped=True)


@pytest.mark.parametrize("question,label", [
    ('Nothing was closed. The window in front is Dolphin. Shall I close it?', "Yes, close it"),
    ("Nothing was closed. The window in front is Konsole. Shall I close its current tab?", "Yes, close it"),
    ("Nothing was changed. Shall I raise the volume from 20 to 90 percent?", "Yes"),
    ("Nothing was changed. Did you mean the screen brightness or the sound volume?", ""),
    ("Nothing was done. Which one do you mean?", ""),
])
def test_buttons_only_for_yes_or_no(question, label):
    assert yes_label(question) == label


def test_long_answers_stay_longer():
    assert answer_seconds("Done.") == 6.0
    assert 10 < answer_seconds("x" * 200) <= 20.0


@pytest.mark.parametrize("tool,args,text", [
    ("see_screen", {}, "Looking at the screen"),
    ("system_info", {}, "Looking that up"),
    ("launch_app", {"query": "Dolphin"}, "Open Dolphin"),
    ("set_level", {"setting": "volume", "percent": 40}, "Set the volume to 40 percent"),
    ("set_level", {"setting": "volume", "change": "lots"}, "Working"),
    ("remember_fact", {"fact": "x"}, "Working"),
])
def test_steps_are_shown_in_words(tool, args, text):
    assert action_check.step_text(tool, args) == text


def test_the_ring_moves_only_while_something_happens():
    for state in ("idle", "typing", "question", "problem", "stopped"):
        assert ring(state, 0.1) == Ring()
    assert ring("working", 0.2).turn != ring("working", 0.4).turn
    assert ring("listening", 1.0, voice=0.9).glow > ring("listening", 1.0, voice=0.0).glow
    assert ring("listening", 0.0).glow < ring("listening", 1.0).glow  # no voice level: it breathes
    assert ring("answer", 0.3).glow > 0.5 and ring("answer", 1.0) == Ring()  # one glow, then still


def test_voice_meter_follows_the_recording(tmp_path):
    wav, meter = tmp_path / "ptt.wav", VoiceMeter()
    assert meter.read(str(wav)) is None

    def speak(loudness):
        wav.write_bytes(b"\0" * 44 + array.array("h", [loudness, -loudness] * 2000).tobytes())
        for _ in range(20):
            level = meter.read(str(wav))
        return level

    assert speak(40) < 0.05  # room noise
    assert speak(3000) > 0.9 and speak(40) < 0.1
    assert VoiceMeter().read(str(wav)) < 0.05


def test_the_recording_reaches_the_bar():
    control_bus.publish_toast("Listening", kind="listening", audio="/dev/shm/x.wav")
    assert bar().audio == "/dev/shm/x.wav"


def test_no_line_runs_from_a_label_to_the_click_marker(monkeypatch):
    app = make_app(monkeypatch)
    app._state = {"now": 100.0, "pw_w": 1920, "pw_h": 1080, "dev_mode": True, "dev_boxes": None,
                  "reticle": {"x": 900, "y": 500, "label": "OK", "expires_at": 101.0}}
    cr = MagicMock()
    cr.text_extents.return_value = SimpleNamespace(width=20.0)
    app._on_draw(None, cr, 1920, 1080)
    calls = [c[0] for c in cr.method_calls]
    after_text = False  # text leaves a point behind, which arc() connects to
    for name in calls:
        assert not (name == "arc" and after_text)
        if name == "show_text":
            after_text = True
        elif name in ("new_path", "new_sub_path", "move_to", "rectangle"):
            after_text = False
    assert "show_text" in calls and "arc" in calls
