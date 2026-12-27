"""Clicks must land on the monitor that was captured, whatever else is plugged in."""
from __future__ import annotations

import json
import time

import pytest
from evdev import ecodes as e

from waypilot import capture, input_ctrl, screen_layout
from waypilot.screen_layout import Frame, LayoutError, Output, _parse_outputs, frame_to_workspace

# The owner's desk: a 4K HDMI monitor at 1.5x and the built-in screen at 1.75x, to its right.
HDMI = Output("HDMI-A-1", 0, 0, 2560, 1440, 1.5)
BUILTIN = Output("eDP-1", 2560, 165, 1463, 914, 1.75)
DESK = [HDMI, BUILTIN]

KWIN_INFO = """KWin Support Information:

Screens
=======
Number of Screens: 2

Screen 0:
---------
Name: HDMI-A-1
Enabled: 1
Geometry: 0,0,2560x1440
Physical size: 600x340mm
Scale: 1.5

Screen 1:
---------
Name: eDP-1
Enabled: 1
Geometry: 2560,165,1463x914
Scale: 1.75

Screen 2:
---------
Name: DP-9
Enabled: 0

Compositing
===========
"""
KSCREEN = (
    "\x1b[01;32mOutput: \x1b[0;0m1 HDMI-A-1 abc\n\tenabled\n\tconnected\n\tGeometry: 0,0 2560x1440\n\tScale: 1.5\n"
    "Output: 2 eDP-1 def\n\tenabled\n\tGeometry: 2560,165 1463x914\n\tScale: 1.75\n"
    "Output: 3 DP-9 ghi\n\tdisabled\n\tGeometry: 0,0 800x600\n\tScale: 1\n"
)


@pytest.mark.parametrize("text", [KWIN_INFO, KSCREEN])
def test_reads_kde_layout(text):
    assert _parse_outputs(text) == DESK


def landing(x, y, frame, outputs):
    """Logical desktop position that KWin gives the pointer: a share of the whole workspace."""
    fx, fy = frame_to_workspace(x, y, frame, outputs)
    _, _, w, h = screen_layout.workspace_rect(outputs)
    return round(fx * w), round(fy * h)


@pytest.mark.parametrize("frame,x,y,want", [
    (Frame(3840, 2160), 1920, 1080, (1280, 720)),  # middle of HDMI
    (Frame(3840, 2160), 0, 0, (0, 0)),
    (Frame(2560, 1600), 1280, 800, (2560 + 732, 165 + 457)),  # middle of the built-in screen
    (Frame(2560, 1600, position=(2560, 165)), 0, 0, (2560, 165)),
])
def test_two_monitors(frame, x, y, want):
    assert landing(x, y, frame, DESK) == want


def test_one_monitor_and_unknown_desktop():
    assert landing(1280, 800, Frame(2560, 1600), [Output("eDP-1", 0, 0, 1463, 914, 1.75)]) == (732, 457)
    assert frame_to_workspace(50, 25, Frame(100, 100), []) == (0.5, 0.25)


def test_refuses_to_guess():
    twins = [Output("DP-1", 0, 0, 1920, 1080, 1.0), Output("DP-2", 1920, 0, 1920, 1080, 1.0)]
    with pytest.raises(LayoutError, match="which monitor"):
        frame_to_workspace(5, 5, Frame(1920, 1080), twins)
    assert landing(5, 5, Frame(1920, 1080, position=(1920, 0)), twins) == (1925, 5)
    with pytest.raises(LayoutError, match="outside"):
        frame_to_workspace(4000, 5, Frame(3840, 2160), DESK)
    with pytest.raises(LayoutError, match="single window"):
        frame_to_workspace(5, 5, Frame(800, 600, "window"), DESK)


def test_click_is_sent_to_the_captured_monitor(real_actions, set_live, monkeypatch):
    set_live("true")
    monkeypatch.setattr(input_ctrl, "get_outputs", lambda: DESK)
    events = []
    monkeypatch.setattr(input_ctrl.UInput, "write", lambda _self, *ev: events.append(ev))
    ctl = input_ctrl.InputController()
    ctl.frame = Frame(2560, 1600)
    ctl.click_abs(1280, 800)
    x, y = events[0][2], events[1][2]
    assert (round(x / 65536 * 4023), round(y / 65536 * 1440)) == (3292, 622)
    assert events[2:] == [(e.EV_KEY, e.BTN_LEFT, 1), (e.EV_KEY, e.BTN_LEFT, 0)]
    with pytest.raises(LayoutError):
        ctl.click_abs(9999, 1)


def test_reader_handles_padded_rows_and_window_captures(tmp_path, monkeypatch):
    raw = tmp_path / "f.rgb"
    row = bytes([1, 2, 3] * 3) + b"\0" * 3  # width 3 is padded from 9 to 12 bytes
    raw.write_bytes(row * 2)
    meta = {"ts": time.time(), "width": 3, "height": 2, "stride": 12, "raw_path": str(raw), "source_type": 2}
    monkeypatch.setattr(capture, "SHM_META", tmp_path / "m.json")
    capture.SHM_META.write_text(json.dumps(meta))
    cap = capture.ScreenCapturer()
    img, _ = cap._try_pipewire_shm()
    assert set(img.getdata()) == {(1, 2, 3)}
    assert cap.last_frame == Frame(3, 2, "window")
