#!/usr/bin/env python3
"""Transparent Click-Through KDE Plasma Wayland Skydive HUD Overlay.

Uses GTK4 + Gtk4LayerShell (wlr-layer-shell OVERLAY layer, empty Cairo input
region so mouse/keyboard events pass straight through to desktop & games).

Must be launched with:
  LD_PRELOAD=/usr/lib/libgtk4-layer-shell.so /usr/bin/python3 src/overlay_hud.py
"""
from __future__ import annotations

import json
import math
import signal
import time
from pathlib import Path

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell as LayerShell  # noqa: E402

CONTROL_PATH = Path("/dev/shm/waypilot-control.json")
OVERLAY_PATH = Path("/dev/shm/waypilot-overlay.json")
SHM_FRAME_META = Path("/dev/shm/waypilot-frame.json")


def _read_json(path: Path) -> dict:
    if not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


class SkydiveOverlayApp(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="dev.waypilot.overlay")
        self.win: Gtk.ApplicationWindow | None = None
        self.area: Gtk.DrawingArea | None = None
        self._state: dict = {}

    def do_activate(self) -> None:
        if self.win is not None:
            return

        css = Gtk.CssProvider()
        css.load_from_string("window, window.background { background-color: transparent; }")
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        win = Gtk.ApplicationWindow(application=self)
        win.set_decorated(False)
        win.set_can_target(False)
        win.set_focusable(False)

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
        win.set_child(area)

        def _make_click_through(widget):
            surf = widget.get_native().get_surface() if widget.get_native() else None
            if surf is not None:
                surf.set_input_region(cairo.Region())

        win.connect("map", _make_click_through)
        win.connect("realize", _make_click_through)

        self.win = win
        self.area = area
        win.present()

        # Re-apply empty input region once surface is mapped, and poll /dev/shm at 20 Hz
        GLib.timeout_add(150, lambda: (_make_click_through(win), False)[1])
        GLib.timeout_add(50, self._tick)

    def _tick(self) -> bool:
        ctrl = _read_json(CONTROL_PATH)
        ov = _read_json(OVERLAY_PATH)
        pw_meta = _read_json(SHM_FRAME_META)
        now = time.time()
        pw_live = bool(pw_meta and (now - float(pw_meta.get("ts", 0.0)) < 2.5))

        self._state = {
            "now": now,
            "estop": bool(ctrl.get("emergency_stop", False)),
            "npu_badge": ov.get("npu_badge", "XDNA2"),
            "pw_live": pw_live,
            "pw_w": int(pw_meta.get("width", 2560)) if pw_meta else 2560,
            "pw_h": int(pw_meta.get("height", 1600)) if pw_meta else 1600,
            "reticle": ov.get("reticle"),
            "toast": ov.get("toast"),
        }
        if self.area is not None:
            self.area.queue_draw()
        return True

    def _rounded_rect(self, cr: cairo.Context, x: float, y: float, w: float, h: float, r: float) -> None:
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def _on_draw(self, _area: Gtk.DrawingArea, cr: cairo.Context, width: int, height: int) -> None:
        # Clear fully transparent
        cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.set_source_rgba(0, 0, 0, 0)
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)

        st = self._state
        now = st.get("now", time.time())
        estop = st.get("estop", False)
        npu_badge = st.get("npu_badge", "XDNA2")
        pw_txt = "PW LIVE" if st.get("pw_live") else "PW OFF"
        status_txt = "E-STOP" if estop else "ARMED"

        # 1. Top-right translucent HUD pill
        pill_text = f"{status_txt}  |  {npu_badge}  |  {pw_txt}  |  ^⌥Space Type · ^⌥V Voice · ^⌥Esc Stop"
        cr.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
        cr.set_font_size(12.5)
        ext = cr.text_extents(pill_text)
        pill_w = ext.width + 42
        pill_h = 30
        px = width - pill_w - 16
        py = 14

        self._rounded_rect(cr, px, py, pill_w, pill_h, 15)
        if estop:
            cr.set_source_rgba(0.65, 0.08, 0.10, 0.88)
        else:
            cr.set_source_rgba(0.08, 0.10, 0.14, 0.78)
        cr.fill_preserve()
        if estop:
            cr.set_source_rgba(1.0, 0.35, 0.35, 0.95)
        else:
            cr.set_source_rgba(0.25, 0.85, 0.95, 0.65)
        cr.set_line_width(1.2)
        cr.stroke()

        # Status dot
        cr.arc(px + 15, py + pill_h / 2, 4.8, 0, 2 * math.pi)
        if estop:
            pulse = 0.55 + 0.45 * math.sin(now * 8.0)
            cr.set_source_rgba(1.0, 0.25, 0.25, pulse)
        else:
            cr.set_source_rgba(0.20, 0.92, 0.55, 0.95)
        cr.fill()

        cr.set_source_rgba(0.95, 0.97, 1.0, 0.96)
        cr.move_to(px + 27, py + 19.5)
        cr.show_text(pill_text)

        # 2. Multi-line HUD Response / Status Card (top-center, word-wrapped up to 4 lines)
        toast = st.get("toast")
        if toast and now < float(toast.get("expires_at", 0.0)):
            msg = str(toast.get("message", "")).replace("\n", " ").strip()
            lvl = toast.get("level", "info")
            cr.set_font_size(13.5)
            max_line_w = min(680.0, width - 80.0)
            words = msg.split()
            lines: list[str] = []
            cur_line = ""
            for w in words:
                cand = f"{cur_line} {w}".strip()
                if cr.text_extents(cand).width <= max_line_w or not cur_line:
                    cur_line = cand
                else:
                    lines.append(cur_line)
                    cur_line = w
                    if len(lines) >= 3:
                        break
            if cur_line and len(lines) < 4:
                lines.append(cur_line)
            if not lines:
                lines = [msg[:80]]

            line_h = 20.0
            content_w = max(cr.text_extents(ln).width for ln in lines)
            tw = content_w + 34.0
            th = len(lines) * line_h + 18.0
            tx = (width - tw) / 2.0
            ty = 54.0
            self._rounded_rect(cr, tx, ty, tw, th, 12)
            if lvl == "danger":
                cr.set_source_rgba(0.75, 0.10, 0.12, 0.92)
            elif lvl == "ok":
                cr.set_source_rgba(0.08, 0.36, 0.22, 0.90)
            else:
                cr.set_source_rgba(0.08, 0.14, 0.24, 0.90)
            cr.fill_preserve()
            cr.set_source_rgba(0.35, 0.85, 1.0, 0.45)
            cr.set_line_width(1.0)
            cr.stroke()

            cr.set_source_rgba(0.97, 0.99, 1.0, 0.98)
            for idx, ln in enumerate(lines):
                cr.move_to(tx + 17.0, ty + 23.0 + idx * line_h)
                cr.show_text(ln)

        # 3. Animated Click Target Reticle
        ret = st.get("reticle")
        if ret and now < float(ret.get("expires_at", 0.0)):
            # Scale from physical framebuffer coordinates (e.g. 2560x1600) to logical GTK surface coords
            sx = width / max(1, st.get("pw_w", width))
            sy = height / max(1, st.get("pw_h", height))
            rx = float(ret["x"]) * sx
            ry = float(ret["y"]) * sy
            rem = float(ret["expires_at"]) - now
            alpha = min(1.0, rem * 2.5)
            radius = 18.0 + 8.0 * math.sin(now * 16.0)

            cr.set_line_width(2.5)
            cr.set_source_rgba(0.0, 0.92, 1.0, 0.92 * alpha)
            cr.arc(rx, ry, radius, 0, 2 * math.pi)
            cr.stroke()

            cr.set_source_rgba(1.0, 0.25, 0.45, 0.95 * alpha)
            cr.arc(rx, ry, 4.0, 0, 2 * math.pi)
            cr.fill()

            # Crosshair ticks
            cr.set_line_width(1.6)
            cr.set_source_rgba(0.0, 0.92, 1.0, 0.85 * alpha)
            for dx1, dy1, dx2, dy2 in [(-28, 0, -10, 0), (10, 0, 28, 0), (0, -28, 0, -10), (0, 10, 0, 28)]:
                cr.move_to(rx + dx1, ry + dy1)
                cr.line_to(rx + dx2, ry + dy2)
            cr.stroke()

            label = str(ret.get("label", ""))
            if label:
                cr.set_font_size(12.5)
                le = cr.text_extents(label)
                lx = max(8.0, min(width - le.width - 20, rx + 24))
                ly = max(24.0, ry - 12)
                self._rounded_rect(cr, lx - 6, ly - 15, le.width + 12, 22, 6)
                cr.set_source_rgba(0.05, 0.08, 0.12, 0.85 * alpha)
                cr.fill()
                cr.set_source_rgba(0.85, 0.98, 1.0, 0.98 * alpha)
                cr.move_to(lx, ly)
                cr.show_text(label)


def main() -> None:
    app = SkydiveOverlayApp()
    signal.signal(signal.SIGINT, lambda *_: app.quit())
    signal.signal(signal.SIGTERM, lambda *_: app.quit())
    app.run(None)


if __name__ == "__main__":
    main()
