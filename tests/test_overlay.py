"""The overlay: what the bar shows, and when the drawing changes (GTK replaced by stand-ins)."""
from __future__ import annotations

import array
import importlib
import math
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from waypilot import action_check, control_bus
from waypilot.bar_view import Ring, View, VoiceMeter, answer_seconds, look, may_move, ring, yes_label
from waypilot.click_effect import ClickEffect


def make_app(monkeypatch):
    gtk = MagicMock()
    gtk.Application = type("Application", (), {"__init__": lambda self, **_k: None})
    gtk.Widget = type("Widget", (), {})
    repo = SimpleNamespace(Gdk=MagicMock(), GLib=MagicMock(), Gtk=gtk, Gtk4LayerShell=MagicMock(), Graphene=MagicMock(), Pango=MagicMock())
    for name, mod in {"gi": MagicMock(repository=repo), "gi.repository": repo, "cairo": MagicMock()}.items():
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, "waypilot.overlay_hud", raising=False)
    app = importlib.import_module("waypilot.overlay_hud").SkydiveOverlayApp()
    sys.modules.pop("waypilot.overlay_hud", None)
    return app


def test_redraws_only_on_change(monkeypatch):
    app = make_app(monkeypatch)

    def tick(now, **state):
        app._state = {"now": now, "estop": False, "dev_boxes": None,
                      "dev_boxes_hidden_until": 0.0, **state}
        return app._needs_redraw()

    assert tick(100) and not tick(101)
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
    ('The closest I can find is "Delete account?". Shall I click that?', "Yes"),
    ('I can\'t read a name on it, but "gear" may be the item at the top right of the screen. Shall I click it?', "Yes"),
    ('I can\'t find "gift card" on this screen. Shall I look on the other one?', "Yes"),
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


def test_the_light_goes_from_the_logo_to_the_click():
    effect = ClickEffect((900.0, 300.0), (500.0, 900.0), leave=27.0)
    assert math.dist(effect.frame(0.01).light, (500, 900)) < 60
    arrived = effect.frame(effect.glide_s + 0.05)
    assert arrived.light is None and arrived.trail[-1] == pytest.approx((900, 300))
    assert effect.frame(effect.glide_s + 0.12).ring == pytest.approx(12.0)
    assert effect.glide_s <= 0.26 and effect.frame(0.8) is None


def test_nothing_glides_without_a_start_or_over_a_short_way():
    for origin in (None, (890.0, 310.0)):
        frame = ClickEffect((900.0, 300.0), origin).frame(0.05)
        assert frame.light is None and not frame.trail and frame.ring_alpha > 0


@pytest.mark.parametrize("start,target", [((800, 900), (100, 100)), ((800, 900), (1500, 850)), ((100, 100), (900, 100))])
def test_the_way_bends_upward(start, target):
    middle = ClickEffect(target, start)._at(0.5)
    assert middle[1] < (start[1] + target[1]) / 2


def test_each_click_is_shown_once_from_the_right_place(monkeypatch):
    app = make_app(monkeypatch)
    app.win, app.bar, app.clicks, app._last_click = MagicMock(), MagicMock(), MagicMock(), 10.0
    app.win.get_width.return_value, app.win.get_height.return_value = 1280, 800
    box = MagicMock(**{"get_x.return_value": 400, "get_y.return_value": 700, "get_width.return_value": 66, "get_height.return_value": 66})
    app.bar.logo.compute_bounds.return_value = (True, box)
    app.bar.moves.return_value = True
    click, picture = {"x": 1000, "y": 400, "ts": 11.0, "dry_run": True}, {"width": 2560, "height": 1600}
    app._show_click(click, picture)
    app._show_click(click, picture)
    app.clicks.show_click.assert_called_once_with((500.0, 200.0), (433.0, 733.0), True, True)
    app.bar.view.state = "idle"
    app._show_click({**click, "ts": 12.0, "dry_run": False}, picture)
    app.clicks.show_click.assert_called_with((500.0, 200.0), None, False, True)


def test_when_the_overlay_may_move():
    assert not may_move({}, 100.0)
    assert may_move({"reticle": {"ts": 99.5}}, 100.0) and not may_move({"reticle": {"ts": 90.0}}, 100.0)
    control_bus.publish_toast("Open Downloads", duration_s=5.0)
    state = control_bus.read_overlay()
    assert may_move(state, state["toast"]["ts"] + 1) and not may_move(state, state["toast"]["ts"] + 6)
    control_bus.publish_toast("Not found", level="danger")
    assert not may_move(control_bus.read_overlay(), state["toast"]["ts"] + 1)


def test_the_spot_asked_about_is_marked_only_while_the_question_is_open(monkeypatch):
    app = make_app(monkeypatch)
    spot = {"id": 1, "kind": "object", "label": "this one?", "x1": 1868, "y1": 68, "x2": 1932, "y2": 132, "cx": 1900, "cy": 100}
    marks = {"region": "question", "screen_w": 2560, "screen_h": 1600, "expires_at": 120.0, "items": [spot]}

    def drawn(now=100.0, asking=True, hidden_until=0.0):
        app._state = {"now": now, "asking": asking, "dev_boxes": marks, "dev_boxes_hidden_until": hidden_until}
        cr = MagicMock()
        app._on_draw(None, cr, 1280, 800)
        assert not cr.show_text.called and not cr.rectangle.called
        return [c.args[:2] for c in cr.arc.call_args_list]

    assert set(drawn()) == {(950.0, 50.0)}
    assert not drawn(asking=False) and not drawn(now=121.0) and not drawn(hidden_until=100.2)


def test_a_light_leads_to_the_spot_of_each_question_once(monkeypatch):
    app = make_app(monkeypatch)
    app.win, app.bar, app.clicks = MagicMock(), MagicMock(), MagicMock()
    app.win.get_width.return_value, app.win.get_height.return_value = 1280, 800
    app._logo_center = lambda: (433.0, 733.0)
    app.bar.moves.return_value = True
    marks = {"region": "question", "screen_w": 2560, "screen_h": 1600, "expires_at": 120.0, "items": [{"cx": 1900, "cy": 100}]}
    app._point_out(marks, 100.0)
    app._point_out(marks, 100.1)
    app.clicks.show_click.assert_called_once_with((950.0, 50.0), (433.0, 733.0), False, True, asks=True)
    app._point_out({**marks, "expires_at": 150.0, "region": "full"}, 130.0)  # developer boxes
    app._point_out({**marks, "expires_at": 129.0}, 130.0)
    assert app.clicks.show_click.call_count == 1
