#!/usr/bin/env python3
"""Waypilot's overlay on KDE Plasma Wayland: one small bar, the click marker and the detection boxes.

Uses GTK4 + Gtk4LayerShell (wlr-layer-shell OVERLAY layer). The surface covers the whole
monitor, but its input region holds only the parts of the bar that can be used, so all
other mouse events pass straight through to desktop & games. The surface always stays
mapped, because KDE forgets that it is hidden from screen capture when it is unmapped.

Must be launched with:
  LD_PRELOAD=/usr/lib/libgtk4-layer-shell.so /usr/bin/python3 src/overlay_hud.py
"""
from __future__ import annotations

import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Graphene", "1.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, Graphene, Gtk, Gtk4LayerShell as LayerShell, Pango  # noqa: E402

# Runs under the system python (for GTK), where the waypilot package is not installed.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from waypilot import typed_command  # noqa: E402
from waypilot.bar_view import (  # noqa: E402
    COUNTDOWN, IDLE, LISTENING, PROBLEM, QUESTION, REDRAW_MS, STOPPED, TYPING, WORKING, Ring, View, VoiceMeter, look, ring,
)
from waypilot.click_effect import HOP_S, TOTAL_S, ClickEffect  # noqa: E402
from waypilot.control_bus import cancel_countdown, clear_typing_request, is_emergency_stopped, microphone_ack  # noqa: E402
from waypilot.screen_layout import pick_gdk_monitor  # noqa: E402

OVERLAY_PATH = Path("/dev/shm/waypilot-overlay.json")
SHM_FRAME_META = Path("/dev/shm/waypilot-frame.json")
ASSETS = Path(__file__).resolve().parents[2] / "assets"
POSITION_FILE = Path.home() / ".cache" / "waypilot" / "bar_position.json"

PANEL_WIDTH = 480
LOGO = 54  # the logo's circle, as high as the panel with one line
GLOW = 6  # px around the logo for its glow, which is also the space between the logo and the panel
BAR_WIDTH = LOGO + GLOW + PANEL_WIDTH
BAR_BOTTOM = 72  # px kept free below the bar, for the KDE panel
ORB = 36
CYAN, RED, AMBER = (0.369, 0.902, 0.980), (1.0, 0.420, 0.369), (1.0, 0.769, 0.420)
BLUE, SHADE = (0.145, 0.451, 0.980), (0.02, 0.08, 0.18)  # the deep blue of the logo, and a shadow

CSS = """
window, window.background { background-color: transparent; }
.bar { background-color: #17191e; border: 1px solid #3a3f48; border-radius: 26px; padding: 8px 16px 8px 9px; color: #ffffff; font-size: 15px; }
.bar.plain { padding-left: 22px; }
.bar.stopped { background-color: #b3261e; border-color: #e0675e; }
.bar label { color: #ffffff; }
.bar label.key { border: 1px solid #5b626d; border-radius: 5px; padding: 1px 6px; font-size: 12px; color: #d5dae1; }
.bar.stopped label.key { border-color: #ffffff; color: #ffffff; }
.bar label.small { font-size: 13px; color: #d5dae1; }
.bar.stopped label.small { color: #ffffff; }
.bar label.dry { font-size: 12px; font-weight: 600; color: #ffc46b; }
.bar entry, .bar entry:focus-within { background: none; border: none; box-shadow: none; outline: none; color: #ffffff; caret-color: #5ee6fa; font-size: 15px; padding: 0; min-height: 30px; }
.bar button { background: none; border: 1px solid #5b626d; box-shadow: none; text-shadow: none; color: #ffffff; border-radius: 10px; min-height: 34px; padding: 4px 16px; font-size: 14px; font-weight: 600; }
.bar button:hover { background-color: #2a2e36; }
.bar button.yes { background-color: #5ee6fa; border-color: #5ee6fa; }
.bar button.yes label { color: #17191e; }
.bar button.mode { min-height: 22px; padding: 1px 8px; font-size: 12px; }
.bar button.mode.dry label { color: #ffc46b; }
.bar button.dismiss { background-color: #343943; border: none; border-radius: 14px; min-width: 28px; min-height: 28px; padding: 0; }
"""

# States that need to be told apart at a glance have a symbol in the panel: strokes on a 24 x 24 grid.
ICONS = {
    LISTENING: [[(7, 10), (7, 14)], [(10, 7), (10, 17)], [(14, 5), (14, 19)], [(17, 9), (17, 15)]],
    PROBLEM: [[(12, 6), (12, 13)], [(12, 17.5), (12, 17.5)]],
    QUESTION: [[(9, 9), (9.6, 7), (12, 6), (14.6, 7), (15, 9), (14, 11), (12, 12.4), (12, 14)], [(12, 17.7), (12, 17.7)]],
}


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def hide_from_capture() -> bool:
    """Ask KWin (Plasma 6.6 or newer) to leave this process's windows out of screen recordings.

    Otherwise Waypilot reads its own bar in the pictures it takes, and it would hide what is below.
    Older versions ignore the property, and the bar then shows in the pictures.
    Returns whether KWin could be asked.
    """
    js = f"for (const w of workspace.windowList()) if (w.pid === {os.getpid()}) w.excludeFromCapture = true;"
    name = f"waypilot_overlay_{os.getpid()}"
    kwin = ["qdbus6", "org.kde.KWin"]
    env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}

    def call(*args: str) -> str:
        return subprocess.run([*kwin, *args], env=env, capture_output=True, text=True, timeout=2.0, check=True).stdout.strip()

    try:
        with tempfile.NamedTemporaryFile("w", prefix="waypilot-kwin-", suffix=".js") as script:
            script.write(js)
            script.flush()
            number = call("/Scripting", "org.kde.kwin.Scripting.loadScript", script.name, name)
            call(f"/Scripting/Script{number}", "org.kde.kwin.Script.run")
            time.sleep(0.06)
            call("/Scripting", "org.kde.kwin.Scripting.unloadScript", name)
        print("[overlay] asked KWin to hide the overlay from screen capture", flush=True)
        return True
    except (OSError, subprocess.SubprocessError) as ex:
        print(f"[overlay] could not hide the overlay from screen capture: {ex}", flush=True)
        return False


class Bar:
    """The bar: the logo in a circle, and beside it a panel with status, answers, questions and the type box."""

    def __init__(self, on_change) -> None:
        self.on_change = on_change  # called when the bar must be drawn again at once
        self.typing = False
        self.dismissed = time.time()  # an old problem is not shown again after a restart
        self.view = View()
        self._shown_at = 0.0
        self._ring_from = 0.0  # when the movement of the ring began
        self.may_move = False  # only once the bar is hidden from capture, where motion would look like a busy screen
        self._moving = False  # the ring is being drawn again and again
        self._voice = VoiceMeter()
        self._waypilot_clicks = False  # Waypilot is clicking somewhere right now
        self._x: float | None = None  # center of the bar as a share of the screen width, None = middle
        self._bottom = BAR_BOTTOM
        self._drag_from = (0.0, 0.0)
        self._load_position()
        try:
            self._logo = cairo.ImageSurface.create_from_png(str(ASSETS / "waypilot-icon-dark.png"))
        except (OSError, cairo.Error) as ex:
            print(f"[overlay] could not read the logo: {ex}", flush=True)
            self._logo = None

        self.box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.box.set_halign(Gtk.Align.START)
        self.box.set_valign(Gtk.Align.END)
        self.box.set_visible(False)

        picture = Gtk.DrawingArea()
        picture.set_draw_func(self._draw_logo)
        self.ring = Gtk.DrawingArea()  # apart from the picture, so that only the ring is drawn again when it moves
        self.ring.set_draw_func(self._draw_ring)
        for area in (picture, self.ring):
            area.set_content_width(LOGO + 2 * GLOW)
            area.set_content_height(LOGO + 2 * GLOW)
        self.logo = Gtk.Overlay()
        self.logo.set_child(picture)
        self.logo.add_overlay(self.ring)
        self.logo.set_valign(Gtk.Align.END)  # it stays in place while the panel grows upward
        self.logo.set_cursor(Gdk.Cursor.new_from_name("grab", None))
        drag = Gtk.GestureDrag()
        drag.connect("drag-begin", self._on_drag_begin)
        drag.connect("drag-update", self._on_drag_update)
        drag.connect("drag-end", lambda *_a: self._save_position())
        self.logo.add_controller(drag)
        self.box.append(self.logo)

        self.panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        self.panel.add_css_class("bar")
        self.panel.set_size_request(PANEL_WIDTH, -1)
        self.panel.set_valign(Gtk.Align.END)
        self.panel.set_margin_bottom(GLOW)
        self.box.append(self.panel)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=11)
        row.set_size_request(-1, ORB)  # the same height with and without a symbol
        self.orb = Gtk.DrawingArea()
        self.orb.set_content_width(ORB)
        self.orb.set_content_height(ORB)
        self.orb.set_valign(Gtk.Align.CENTER)
        self.orb.set_draw_func(self._draw_orb)

        self.label = Gtk.Label(xalign=0.0)
        self.label.set_wrap(True)
        self.label.set_max_width_chars(1)  # wrap at the width of the bar, not at the text's own width
        self.label.set_lines(6)
        self.label.set_ellipsize(Pango.EllipsizeMode.END)
        self.label.set_hexpand(True)

        self.entry = Gtk.Entry()
        self.entry.set_has_frame(False)
        self.entry.set_hexpand(True)
        self.entry.set_placeholder_text("Type a command")
        self.entry.connect("activate", self._on_submit)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.entry.add_controller(keys)

        self.dry = Gtk.Label(label="Dry run")
        self.dry.add_css_class("dry")
        self.mode = Gtk.Button()
        self.mode.add_css_class("mode")
        self.mode.set_valign(Gtk.Align.CENTER)
        self.mode.set_focusable(False)
        self.mode.connect("clicked", lambda _b: self._show_mode(typed_command.toggle_live()))
        self.key = Gtk.Label()
        self.key.add_css_class("key")
        self.key.set_valign(Gtk.Align.CENTER)
        self.key_does = Gtk.Label()
        self.key_does.add_css_class("small")
        self.mute = Gtk.Button(label="Mute mic")
        self.mute.add_css_class("mode")
        self.mute.set_focusable(False)
        self.mute.set_valign(Gtk.Align.CENTER)
        self.mute.set_tooltip_text("Stop continuous listening")
        self.mute.connect("clicked", lambda _b: microphone_ack(self.view.mic_session, mute=True))
        self.close = Gtk.Button(label="\u00d7")
        self.close.add_css_class("dismiss")
        self.close.set_valign(Gtk.Align.CENTER)
        self.close.set_tooltip_text("Dismiss")
        self.close.connect("clicked", lambda _b: self._dismiss())
        for part in (self.orb, self.label, self.entry, self.dry, self.mode, self.key, self.key_does, self.mute, self.close):
            row.append(part)
        self.panel.append(row)

        self.foot = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)  # how to cancel, below the text that needs the width
        self.foot.set_margin_bottom(4)
        escape = Gtk.Label(label="Esc")
        escape.add_css_class("key")
        self.hint = Gtk.Label()
        self.hint.add_css_class("small")
        self.foot.append(escape)
        self.foot.append(self.hint)
        self.panel.append(self.foot)

        self.choices = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.choices.set_margin_start(ORB + 11)
        self.yes = Gtk.Button(label="Yes")
        self.yes.add_css_class("yes")
        self.yes.connect("clicked", lambda _b: self._answer("yes"))
        no = Gtk.Button(label="No")
        no.connect("clicked", lambda _b: self._answer("no"))
        self.choices.append(self.yes)
        self.choices.append(no)
        self.panel.append(self.choices)

    # --- what it shows -------------------------------------------------------------

    def update(self, overlay: dict, stopped: bool, now: float) -> bool:
        """Show the current state. Returns True if the bar changed."""
        self._waypilot_clicks = now < float((overlay.get("reticle") or {}).get("expires_at", 0.0))
        view = look(overlay, stopped, self.typing, now, self.dismissed)
        if view == self.view:
            return False
        shown_at = time.monotonic()
        if not (view.state == self.view.state and view.state in (WORKING, COUNTDOWN)):  # from step to step the light travels on
            self._ring_from = shown_at
        self.view, self._shown_at = view, shown_at
        state = view.state
        self.box.set_visible(state != IDLE)
        (self.panel.add_css_class if view.stopped else self.panel.remove_css_class)("stopped")
        has_symbol = state in ICONS or state == STOPPED
        self.orb.set_visible(has_symbol)
        (self.panel.remove_css_class if has_symbol else self.panel.add_css_class)("plain")
        self.label.set_visible(state != TYPING)
        self.label.set_text(view.text)
        self.entry.set_visible(state == TYPING)
        self.mode.set_visible(state == TYPING and not view.stopped)
        self.dry.set_visible(view.dry_run and state in (LISTENING, WORKING, COUNTDOWN))
        key, does = ("Ctrl Win U", "resumes") if view.stopped else {
            TYPING: ("Enter", ""), WORKING: ("Ctrl Win Esc", "stops")
        }.get(state, ("", ""))
        self.key.set_text(key)
        self.key.set_visible(bool(key))
        self.key_does.set_text(does)
        self.key_does.set_visible(bool(does))
        self.foot.set_visible(state == COUNTDOWN)
        self.hint.set_text(view.hint)
        self.label.set_lines(12 if state == COUNTDOWN else 6)
        self.mute.set_visible(bool(view.mic_session))
        self.close.set_visible(state in (PROBLEM, COUNTDOWN) or (state == QUESTION and not view.yes_label))
        self.choices.set_visible(bool(view.yes_label))
        self.yes.set_label(view.yes_label or "Yes")
        self.orb.queue_draw()
        self._voice = VoiceMeter()
        self._start_moving()
        return True

    def usable_parts(self) -> list:
        """The widgets that take the mouse. Nothing does while Waypilot works, so that its own clicks get through."""
        state = self.view.state
        mute = [self.mute] if self.view.mic_session else []
        if state in (IDLE, WORKING):
            return mute
        if state == TYPING or self.view.yes_label:
            return [self.logo, self.panel]
        return mute + ([self.logo, self.close] if self.close.get_visible() else [self.logo])

    def _start_moving(self) -> None:
        """Draw the ring, and keep drawing it for as long as it moves. While it is still this costs nothing."""
        self.ring.queue_draw()
        if not self._moving and self._ring_now().moving:
            self._moving = True
            self._move_later()

    def _move_later(self) -> None:
        GLib.timeout_add(REDRAW_MS.get(self.view.state, 50), self._move)

    def _move(self) -> bool:
        self.ring.queue_draw()
        self._moving = self._ring_now().moving
        if self._moving:
            self._move_later()
        return False

    def moves(self) -> bool:
        return self.may_move and Gtk.Settings.get_default().get_property("gtk-enable-animations")

    def _ring_now(self, voice: float | None = None) -> Ring:
        if not self.moves():
            return Ring()
        return ring(self.view.state, time.monotonic() - self._ring_from, voice, self.view.seconds)

    def _draw_ring(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        now = self._ring_now(self._voice.read(self.view.audio) if self.view.audio else None)
        color = RED if self.view.stopped else CYAN
        radius = LOGO / 2 - 0.75
        cr.translate(width / 2, height / 2)
        if now.glow > 0:
            light = cairo.RadialGradient(0, 0, radius - 9, 0, 0, radius + GLOW)
            light.add_color_stop_rgba(0.0, *color, 0.0)
            light.add_color_stop_rgba(9 / (9 + GLOW), *color, 0.85 * now.glow)
            light.add_color_stop_rgba(1.0, *color, 0.0)
            cr.set_source(light)
            cr.arc(0, 0, radius + GLOW, 0, 2 * math.pi)
            cr.fill()
        cr.set_source_rgba(*color, 1.0 if now.turn is None else 0.3)
        cr.set_line_width(1.5 + 1.5 * now.glow)
        cr.arc(0, 0, radius, 0, 2 * math.pi)
        cr.stroke()
        if now.turn is None:
            return
        # A light with a fading tail, clockwise from the top.
        cr.rotate(now.turn * 2 * math.pi - math.pi / 2)
        pieces, tail = 36, 1.3 * math.pi
        cr.set_line_width(2.5)
        for i in range(pieces):
            cr.set_source_rgba(*color, ((i + 1) / pieces) ** 2)
            cr.arc(0, 0, radius, -tail * (1 - i / pieces), -tail * (1 - (i + 1) / pieces) + 0.01)
            cr.stroke()
        head = cairo.RadialGradient(radius, 0, 0, radius, 0, GLOW)
        head.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 1.0)
        head.add_color_stop_rgba(0.3, *color, 0.8)
        head.add_color_stop_rgba(1.0, *color, 0.0)
        cr.set_source(head)
        cr.arc(radius, 0, GLOW, 0, 2 * math.pi)
        cr.fill()

    def _draw_logo(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        cr.arc(width / 2, height / 2, LOGO / 2 - 0.75, 0, 2 * math.pi)
        cr.set_source_rgb(0.09, 0.098, 0.118)
        cr.fill()
        if self._logo is not None:
            cr.translate(GLOW, GLOW)
            cr.scale(LOGO / self._logo.get_width(), LOGO / self._logo.get_height())
            cr.set_source_surface(self._logo, 0, 0)
            cr.get_source().set_filter(cairo.FILTER_BEST)
            cr.paint()

    def _draw_orb(self, _area, cr: cairo.Context, width: int, height: int) -> None:
        state = self.view.state
        stopped = self.view.stopped
        color = (1.0, 1.0, 1.0) if stopped else {PROBLEM: RED, QUESTION: AMBER}.get(state, CYAN)
        cr.set_source_rgb(*color)
        cr.arc(width / 2, height / 2, min(width, height) / 2, 0, 2 * math.pi)
        cr.fill()
        size = min(width, height) - 10
        cr.translate((width - size) / 2, (height - size) / 2)
        cr.scale(size / 24, size / 24)
        if state == STOPPED:
            cr.set_source_rgb(0.702, 0.149, 0.118)
            cr.rectangle(7, 7, 10, 10)
            cr.fill()
            return
        cr.set_source_rgb(0.09, 0.098, 0.118)
        cr.set_line_width(2.6)
        cr.set_line_cap(cairo.LINE_CAP_ROUND)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        for stroke in ICONS.get(state, []):
            cr.move_to(*stroke[0])
            for point in stroke[1:]:
                cr.line_to(*point)
            cr.stroke()

    # --- what the user does ----------------------------------------------------------

    def start_typing(self) -> None:
        self.typing = True
        self.entry.set_text("")
        self._show_mode(typed_command.wants_live())

    def stop_typing(self) -> None:
        self.typing = False
        self.on_change()

    def _show_mode(self, live: bool) -> None:
        self.mode.set_label("Live" if live else "Dry run")
        (self.mode.remove_css_class if live else self.mode.add_css_class)("dry")

    def _on_key(self, _keys, keyval, _code, _state) -> bool:
        if keyval != Gdk.KEY_Escape:
            return False
        self.stop_typing()
        return True

    def _on_submit(self, _entry) -> None:
        text = self.entry.get_text()
        typed_command.submit(text)
        self.stop_typing()

    def _click_is_the_users(self) -> bool:
        """False for a click that Waypilot made itself, or one meant for what was there a moment ago."""
        return not self._waypilot_clicks and time.monotonic() - self._shown_at > 0.4

    def _dismiss(self) -> None:
        if self._click_is_the_users():
            if self.view.state == COUNTDOWN:
                cancel_countdown("click")
            self.dismissed = self.view.message_id
            self.on_change()

    def _answer(self, word: str) -> None:
        if self._click_is_the_users():
            live = not self.view.dry_run
            self.dismissed = self.view.message_id
            typed_command.ask(word, live)
            self.on_change()

    # --- where it is -------------------------------------------------------------------

    def place(self, width: int, height: int) -> None:
        """Keep the bar at the user's spot, and inside the screen."""
        center = width * (0.5 if self._x is None else self._x)
        left = round(max(8, min(width - BAR_WIDTH - 8, center - BAR_WIDTH / 2))) - GLOW
        bottom = round(max(8, min(height - 160, self._bottom))) - GLOW
        if self.box.get_margin_start() != left or self.box.get_margin_bottom() != bottom:
            self.box.set_margin_start(left)
            self.box.set_margin_bottom(bottom)

    def _on_drag_begin(self, _drag, _x, _y) -> None:
        self._drag_from = (self.box.get_margin_start(), self.box.get_margin_bottom())
        self._drag_at = self._pointer(_drag)

    def _pointer(self, drag) -> tuple[float, float]:
        """The pointer on the screen. Offsets from the moving logo would make the bar jump."""
        event = drag.get_last_event(None)
        found, x, y = event.get_position() if event is not None else (False, 0.0, 0.0)
        return (x, y) if found else (0.0, 0.0)

    def _on_drag_update(self, drag, _dx, _dy) -> None:
        x, y = self._pointer(drag)
        root = self.box.get_root()
        left = self._drag_from[0] + x - self._drag_at[0]
        self._x = (left + GLOW + BAR_WIDTH / 2) / max(1, root.get_width())
        self._bottom = self._drag_from[1] + GLOW - (y - self._drag_at[1])
        self.place(root.get_width(), root.get_height())

    def _load_position(self) -> None:
        saved = _read_json(POSITION_FILE)
        try:
            self._x, self._bottom = float(saved["x"]), float(saved["bottom"])
        except (KeyError, TypeError, ValueError):
            pass

    def _save_position(self) -> None:
        if self._x is None:
            return
        POSITION_FILE.parent.mkdir(parents=True, exist_ok=True)
        POSITION_FILE.write_text(json.dumps({"x": round(self._x, 4), "bottom": round(self._bottom)}), encoding="utf-8")


def _between(a: tuple[float, ...], b: tuple[float, ...], share: float) -> tuple[float, ...]:
    return tuple(x + (y - x) * share for x, y in zip(a, b))


class ClickLayer(Gtk.Widget):
    """Shows Waypilot's clicks. It draws a few small pieces, so that smooth motion does not redraw the whole screen."""

    def __init__(self) -> None:
        super().__init__()
        self.set_can_target(False)
        self._effect: ClickEffect | None = None
        self._dry_run = False
        self._asks = False
        self._began = 0.0
        self._timer = 0

    def show_click(self, target: tuple[float, float], logo: tuple[float, float] | None, dry_run: bool, glide: bool, asks: bool = False) -> None:
        """Start at the last click if that was just now, else at the logo. Without a visible logo nothing glides.

        asks: the spot of a question. An amber light leads the eye there, and nothing looks like a click.
        """
        now = time.monotonic()
        if not glide:
            self._effect = ClickEffect(target, None)
        elif not asks and self._effect is not None and now - self._began < HOP_S:
            self._effect = ClickEffect(target, self._effect.target)
        else:
            self._effect = ClickEffect(target, logo, leave=LOGO / 2)
        self._dry_run, self._asks, self._began = dry_run, asks, now
        if not self._timer:
            self._timer = self.add_tick_callback(self._next_frame)
        self.queue_draw()

    def forget(self) -> None:
        """The last click was on another monitor."""
        self._effect = None

    def _next_frame(self, _widget, _clock) -> bool:
        self.queue_draw()
        if time.monotonic() - self._began < TOTAL_S:
            return True
        self._timer = 0
        return False

    def do_snapshot(self, snapshot) -> None:
        frame = self._effect and self._effect.frame(time.monotonic() - self._began)
        if not frame:
            return

        def piece(x1: float, y1: float, x2: float, y2: float, pad: float) -> cairo.Context:
            left, top = math.floor(min(x1, x2) - pad), math.floor(min(y1, y2) - pad)
            right, bottom = math.ceil(max(x1, x2) + pad), math.ceil(max(y1, y2) + pad)
            return snapshot.append_cairo(Graphene.Rect().init(left, top, right - left, bottom - top))

        faint, bright = (AMBER, AMBER) if self._asks else (BLUE, CYAN)
        steps = max(1, len(frame.trail) - 1)
        for i, (a, b) in enumerate(zip(frame.trail, frame.trail[1:])):
            share = (i + 1) / steps
            cr = piece(*a, *b, 5)
            # A dark edge keeps the light visible on white pages.
            for width, color, alpha in ((2 + 3 * share, SHADE, 0.28), (0.6 + 2 * share, _between(faint, bright, share), 0.95)):
                cr.set_line_width(width)
                cr.set_source_rgba(*color, alpha * share ** 1.5 * frame.trail_strength)
                cr.move_to(*a)
                cr.line_to(*b)
                cr.stroke()
        x, y = self._effect.target
        if not self._asks and (frame.ring_alpha > 0 or frame.ripple_alpha > 0):
            cr = piece(x, y, x, y, 40)
            for width, color, alpha in ((4.5, SHADE, 0.3), (2.0, CYAN, 1.0)):
                cr.set_line_width(width)
                if self._dry_run:
                    cr.set_dash([frame.ring * 2 * math.pi / 16])  # 8 dashes
                cr.set_source_rgba(*color, alpha * frame.ring_alpha)
                cr.arc(x, y, max(1.0, frame.ring), 0, 2 * math.pi)
                cr.stroke()
                cr.set_dash([])
            cr.set_line_width(1.5)
            cr.set_source_rgba(*BLUE, frame.ripple_alpha)
            cr.arc(x, y, frame.ripple, 0, 2 * math.pi)
            cr.stroke()
            for radius, color in ((4.0, BLUE), (2.0, (1.0, 1.0, 1.0))):
                cr.set_source_rgba(*color, frame.ring_alpha)
                cr.arc(x, y, radius, 0, 2 * math.pi)
                cr.fill()
        if frame.light is not None:
            x, y = frame.light
            cr = piece(x, y, x, y, 12)
            glow = cairo.RadialGradient(x, y, 0, x, y, 11)
            glow.add_color_stop_rgba(0.0, 1.0, 1.0, 1.0, 1.0)
            glow.add_color_stop_rgba(0.25, *bright, 0.95)
            glow.add_color_stop_rgba(0.5, *faint, 0.4)
            glow.add_color_stop_rgba(1.0, *faint, 0.0)
            cr.set_source(glow)
            cr.arc(x, y, 11, 0, 2 * math.pi)
            cr.fill()


class SkydiveOverlayApp(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="dev.waypilot.overlay")
        self.win: Gtk.ApplicationWindow | None = None
        self.area: Gtk.DrawingArea | None = None
        self._state: dict = {}
        self._connector: str | None = None
        self._next_mic_check = 0.0
        self._drawn: str | None = None  # what is on screen now
        self.bar: Bar | None = None
        self.clicks: ClickLayer | None = None
        self._last_mark = 0.0  # the question whose spot was pointed out
        self._last_click = time.time()  # clicks from before the start are not shown
        self._input_parts: list | None = None  # rectangles that take the mouse now

    def do_activate(self) -> None:
        if self.win is not None:
            return

        css = Gtk.CssProvider()
        css.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        win = Gtk.ApplicationWindow(application=self)
        win.set_decorated(False)

        LayerShell.init_for_window(win)
        LayerShell.set_namespace(win, "waypilot-hud")
        LayerShell.set_layer(win, LayerShell.Layer.OVERLAY)
        LayerShell.set_keyboard_mode(win, LayerShell.KeyboardMode.NONE)
        LayerShell.set_exclusive_zone(win, -1)
        for edge in (LayerShell.Edge.TOP, LayerShell.Edge.BOTTOM, LayerShell.Edge.LEFT, LayerShell.Edge.RIGHT):
            LayerShell.set_anchor(win, edge, True)

        area = Gtk.DrawingArea()
        area.set_hexpand(True)
        area.set_vexpand(True)
        area.set_can_target(False)
        area.set_draw_func(self._on_draw)
        self.bar = Bar(on_change=self._tick)
        layers = Gtk.Overlay()
        layers.set_child(area)
        layers.add_overlay(self.bar.box)
        self.clicks = ClickLayer()
        layers.add_overlay(self.clicks)
        win.set_child(layers)

        self.win = win
        self.area = area
        win.connect("map", self._on_map)
        self._follow_watched_monitor()
        win.present()

        # Poll /dev/shm at 20 Hz
        GLib.timeout_add(50, self._poll)
        GLib.timeout_add(1000, self._follow_watched_monitor)

    def _on_map(self, _win) -> None:
        self._input_parts = None
        self._set_input_region()
        # KWin makes a new window for each mapped surface, a moment after GTK maps it.
        self.bar.may_move = False
        GLib.timeout_add(400, lambda: threading.Thread(target=self._hide_from_capture, daemon=True).start())

    def _hide_from_capture(self) -> None:
        self.bar.may_move = hide_from_capture()

    def _set_input_region(self) -> None:
        """Let every click through, except on the parts of the bar that can be used now."""
        surf = self.win.get_surface()
        if surf is None:
            return
        parts = []
        for widget in self.bar.usable_parts():
            ok, b = widget.compute_bounds(self.win)
            if ok and b.get_width() > 0:
                parts.append((math.floor(b.get_x()), math.floor(b.get_y()), math.ceil(b.get_width()), math.ceil(b.get_height())))
        if parts != self._input_parts:
            self._input_parts = parts
            surf.set_input_region(cairo.Region([cairo.RectangleInt(*p) for p in parts]))
            self.area.queue_draw()  # the new region takes effect with the next frame

    def _set_keyboard(self, wanted: bool) -> None:
        mode = LayerShell.KeyboardMode.EXCLUSIVE if wanted else LayerShell.KeyboardMode.NONE
        if LayerShell.get_keyboard_mode(self.win) != mode:
            LayerShell.set_keyboard_mode(self.win, mode)
            self.area.queue_draw()
        if wanted:
            self.bar.entry.grab_focus_without_selecting()

    def _follow_watched_monitor(self) -> bool:
        """Draw on the monitor being captured, so that boxes and the click marker line up."""
        mon = pick_gdk_monitor(Gdk.Display.get_default())
        if mon is not None and self.win is not None and mon.get_connector() != self._connector:
            self._connector = mon.get_connector()
            LayerShell.set_monitor(self.win, mon)
            self._input_parts = None  # the surface is recreated on the new monitor
            self._drawn = None
            self.clicks.forget()
            print(f"[overlay] drawing on {self._connector}", flush=True)
        return True

    def _poll(self) -> bool:
        self._tick()
        return True

    def _tick(self) -> None:
        ov = _read_json(OVERLAY_PATH)
        pw_meta = _read_json(SHM_FRAME_META)
        now = time.time()

        self._state = {
            "now": now,
            "estop": is_emergency_stopped(),
            "pw_w": int(pw_meta.get("width", 2560)) if pw_meta else 2560,
            "pw_h": int(pw_meta.get("height", 1600)) if pw_meta else 1600,
            "dev_mode": bool(ov.get("dev_mode", False)),
            "dev_boxes": ov.get("dev_boxes"),
            "asking": self.bar is not None and self.bar.view.state == QUESTION,
            "dev_boxes_hidden_until": float(ov.get("dev_boxes_hidden_until", 0.0) or 0.0),
        }
        if self.area is not None and self._needs_redraw():
            self.area.queue_draw()
        if self.bar is None:
            return
        if ov.get("typing_at"):
            clear_typing_request()
            if self.bar.typing:
                self.bar.typing = False  # a second tap closes the type box
            else:
                self.bar.start_typing()
        if self.bar.update(ov, self._state["estop"], now):
            self._set_keyboard(self.bar.typing)
        if self.bar.view.mic_session and self.bar.mute.get_mapped() and now >= self._next_mic_check:
            self._next_mic_check = now + 0.45
            self._check_mic(self.bar.view.mic_session)
        self.bar.place(self.win.get_width(), self.win.get_height())
        self._set_input_region()
        self._show_click(ov.get("reticle") or {}, pw_meta)
        if self._state["asking"]:
            self._point_out(ov.get("dev_boxes") or {}, now)

    def _check_mic(self, session: str) -> None:
        """Only renew listening while the indicator is mapped and KDE reports an unlocked screen."""
        from gi.repository import Gio

        def checked(bus, result):
            try:
                locked, = bus.call_finish(result).unpack()
            except GLib.Error:
                locked = True
            if self.bar and session == self.bar.view.mic_session:
                microphone_ack(session, mute=locked or not self.bar.mute.get_mapped())

        bus = self.get_dbus_connection()
        if bus is not None:
            bus.call("org.freedesktop.ScreenSaver", "/ScreenSaver", "org.freedesktop.ScreenSaver",
                     "GetActive", None, GLib.VariantType.new("(b)"), Gio.DBusCallFlags.NONE,
                     350, None, checked)

    def _show_click(self, click: dict, picture: dict) -> None:
        if float(click.get("ts", 0.0)) <= self._last_click:
            return
        self._last_click = float(click["ts"])
        # From the pixels of the captured picture to those of this window.
        target = (
            float(click["x"]) * self.win.get_width() / max(1, int(picture.get("width", 2560))),
            float(click["y"]) * self.win.get_height() / max(1, int(picture.get("height", 1600))),
        )
        self.clicks.show_click(target, self._logo_center(), bool(click.get("dry_run")), self.bar.moves())

    def _logo_center(self) -> tuple[float, float] | None:
        if self.bar.view.state != IDLE:
            ok, b = self.bar.logo.compute_bounds(self.win)
            if ok and b.get_width() > 0:
                return b.get_x() + b.get_width() / 2, b.get_y() + b.get_height() / 2
        return None

    def _point_out(self, marks: dict, now: float) -> None:
        """Lead the eye to the spot of a new question once. Its ring alone is easy to miss on a large screen."""
        ends = float(marks.get("expires_at", 0.0))
        if marks.get("region") != "question" or not marks.get("items") or ends <= now or ends == self._last_mark:
            return
        self._last_mark = ends
        spot = marks["items"][0]
        target = (
            float(spot["cx"]) * self.win.get_width() / max(1, int(marks["screen_w"])),
            float(spot["cy"]) * self.win.get_height() / max(1, int(marks["screen_h"])),
        )
        self.clicks.show_click(target, self._logo_center(), False, self.bar.moves(), asks=True)

    def _needs_redraw(self) -> bool:
        """Redraw only when the picture changes. Constant redraws cost power and make KDE resend the whole screen."""
        st = self._state
        now = st["now"]

        def left(item) -> float:
            return float((item or {}).get("expires_at", 0.0)) - now

        boxes_hidden = now < st["dev_boxes_hidden_until"]
        looks = json.dumps([
            {k: v for k, v in st.items() if k not in ("now", "estop", "dev_boxes_hidden_until")},
            boxes_hidden, left(st["dev_boxes"]) > 0,
        ])
        changed = looks != self._drawn
        self._drawn = looks
        fading = (0 < left(st["dev_boxes"]) < 1.6 and not boxes_hidden)
        return changed or fading

    @staticmethod
    def _draw_asked_spots(cr: cairo.Context, marks: dict, width: int, height: int, now: float) -> None:
        """A ring around what the bar asks about, in the color of its question symbol."""
        sx, sy = width / max(1, int(marks["screen_w"])), height / max(1, int(marks["screen_h"]))
        fade = min(1.0, max(0.25, (float(marks["expires_at"]) - now) / 1.5))
        for item in marks.get("items") or []:
            x, y = float(item["cx"]) * sx, float(item["cy"]) * sy
            radius = max(20.0, (float(item["x2"]) - float(item["x1"])) * sx / 2)
            for line, color, alpha in ((6.0, SHADE, 0.35), (3.0, AMBER, 1.0)):
                cr.new_path()
                cr.arc(x, y, radius, 0, 2 * math.pi)
                cr.set_line_width(line)
                cr.set_source_rgba(*color, alpha * fade)
                cr.stroke()

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        # Clear fully transparent
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        st = self._state
        now = st.get("now", time.time())
        dev_mode = bool(st.get("dev_mode", False))
        dev_boxes = st.get("dev_boxes")
        hidden_until = float(st.get("dev_boxes_hidden_until", 0.0) or 0.0)

        # 0. Developer / Test Mode Live Virtual Clicking Boxes (drawn underneath the click marker, 100% click-through)
        if now >= hidden_until:
            if dev_mode:
                # Subtle physical-pixel coordinate edge ticks along top and left edges
                phys_w = int((dev_boxes or {}).get("screen_w") or st.get("pw_w", 2560))
                phys_h = int((dev_boxes or {}).get("screen_h") or st.get("pw_h", 1600))
                sx_r = width / max(1, phys_w)
                sy_r = height / max(1, phys_h)
                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_NORMAL)
                cr.set_font_size(9.5)
                cr.set_line_width(1.0)
                for px_val in range(0, phys_w, 200):
                    lx = px_val * sx_r
                    cr.set_source_rgba(0.0, 0.88, 1.0, 0.45)
                    cr.move_to(lx, 0)
                    cr.line_to(lx, 10)
                    cr.stroke()
                    cr.set_source_rgba(0.85, 0.96, 1.0, 0.65)
                    cr.move_to(lx + 2, 10)
                    cr.show_text(str(px_val))
                for py_val in range(200, phys_h, 200):
                    ly = py_val * sy_r
                    cr.set_source_rgba(1.0, 0.78, 0.20, 0.45)
                    cr.move_to(0, ly)
                    cr.line_to(10, ly)
                    cr.stroke()
                    cr.set_source_rgba(1.0, 0.90, 0.55, 0.70)
                    cr.move_to(3, ly + 11)
                    cr.show_text(str(py_val))

            if isinstance(dev_boxes, dict) and dev_boxes.get("region") == "question":
                if st.get("asking") and now < float(dev_boxes.get("expires_at", 0.0)):
                    self._draw_asked_spots(cr, dev_boxes, width, height, now)
            elif isinstance(dev_boxes, dict) and now < float(dev_boxes.get("expires_at", 0.0)):
                items = dev_boxes.get("items") or []
                sw = max(1, int(dev_boxes.get("screen_w", st.get("pw_w", width))))
                sh = max(1, int(dev_boxes.get("screen_h", st.get("pw_h", height))))
                sx = width / sw
                sy = height / sh
                rem = float(dev_boxes.get("expires_at", now)) - now
                fade = min(1.0, max(0.25, rem / 1.5))

                cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
                for item in items:
                    x1 = float(item["x1"]) * sx
                    y1 = float(item["y1"]) * sy
                    x2 = float(item["x2"]) * sx
                    y2 = float(item["y2"]) * sy
                    cx = float(item["cx"]) * sx
                    cy = float(item["cy"]) * sy
                    bw = max(2.0, x2 - x1)
                    bh = max(2.0, y2 - y1)
                    kind = str(item.get("kind", "object"))
                    is_text = kind == "text"

                    # Subtle box fill + crisp border (cyan = NPU icon, lime-green = OCR text)
                    if is_text:
                        cr.set_source_rgba(0.18, 0.94, 0.45, 0.07 * fade)
                    else:
                        cr.set_source_rgba(0.0, 0.90, 1.0, 0.06 * fade)
                    cr.rectangle(x1, y1, bw, bh)
                    cr.fill()

                    if is_text:
                        cr.set_source_rgba(0.22, 0.96, 0.48, 0.82 * fade)
                    else:
                        cr.set_source_rgba(0.0, 0.92, 1.0, 0.85 * fade)
                    cr.set_line_width(1.6)
                    cr.rectangle(x1, y1, bw, bh)
                    cr.stroke()

                    # Exact click-center red dot with white halo
                    cr.set_source_rgba(1.0, 1.0, 1.0, 0.90 * fade)
                    cr.arc(cx, cy, 3.6, 0, 2 * math.pi)
                    cr.fill()
                    cr.set_source_rgba(1.0, 0.20, 0.30, 0.95 * fade)
                    cr.arc(cx, cy, 2.5, 0, 2 * math.pi)
                    cr.fill()

                    # Compact [id] badge (+ short text preview for OCR boxes)
                    lbl = str(item.get("label", ""))
                    if is_text and lbl:
                        tag = f"{item['id']}:{lbl[:16]}"
                    else:
                        tag = str(item["id"])
                    cr.set_font_size(10.0)
                    te = cr.text_extents(tag)
                    tw = te.width + 7.0
                    th = 13.5
                    bx = max(2.0, min(width - tw - 2.0, x1))
                    by = max(2.0, y1 - th - 1.0)
                    cr.set_source_rgba(0.04, 0.06, 0.10, 0.84 * fade)
                    cr.rectangle(bx, by, tw, th)
                    cr.fill()
                    if is_text:
                        cr.set_source_rgba(0.55, 1.0, 0.65, 0.98 * fade)
                    else:
                        cr.set_source_rgba(1.0, 0.95, 0.25, 0.98 * fade)
                    cr.move_to(bx + 3.5, by + 10.2)
                    cr.show_text(tag)



def main() -> None:
    app = SkydiveOverlayApp()
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    app.run(None)


if __name__ == "__main__":
    main()
