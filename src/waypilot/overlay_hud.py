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
import sys
import time
from pathlib import Path

import cairo
import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell as LayerShell  # noqa: E402

# Runs under the system python (for GTK), where the waypilot package is not installed.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from waypilot.screen_layout import pick_gdk_monitor  # noqa: E402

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
        self._connector: str | None = None
        self._drawn: str | None = None  # what is on screen now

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

        win.connect("map", self._make_click_through)
        win.connect("realize", self._make_click_through)

        self.win = win
        self.area = area
        self._follow_watched_monitor()
        win.present()

        # Re-apply empty input region once surface is mapped, and poll /dev/shm at 20 Hz
        GLib.timeout_add(150, lambda: (self._make_click_through(win), False)[1])
        GLib.timeout_add(50, self._tick)
        GLib.timeout_add(1000, self._follow_watched_monitor)

    @staticmethod
    def _make_click_through(widget) -> None:
        surf = widget.get_native().get_surface() if widget.get_native() else None
        if surf is not None:
            surf.set_input_region(cairo.Region())

    def _follow_watched_monitor(self) -> bool:
        """Draw on the monitor being captured, so that boxes and the click marker line up."""
        mon = pick_gdk_monitor(Gdk.Display.get_default())
        if mon is not None and self.win is not None and mon.get_connector() != self._connector:
            self._connector = mon.get_connector()
            LayerShell.set_monitor(self.win, mon)
            # The surface is recreated on the new monitor; it must stay click-through there.
            GLib.timeout_add(150, lambda: (self._make_click_through(self.win), False)[1])
            self._drawn = None
            print(f"[overlay] drawing on {self._connector}", flush=True)
        return True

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
            "dev_mode": bool(ov.get("dev_mode", False)),
            "dev_boxes": ov.get("dev_boxes"),
            "dev_boxes_hidden_until": float(ov.get("dev_boxes_hidden_until", 0.0) or 0.0),
        }
        if self.area is not None and self._needs_redraw():
            self.area.queue_draw()
        return True

    def _needs_redraw(self) -> bool:
        """Redraw only when the picture changes. Constant redraws cost power and make KDE resend the whole screen."""
        st = self._state
        now = st["now"]

        def left(item) -> float:
            return float((item or {}).get("expires_at", 0.0)) - now

        boxes_hidden = now < st["dev_boxes_hidden_until"]
        looks = json.dumps([
            {k: v for k, v in st.items() if k not in ("now", "dev_boxes_hidden_until")},
            boxes_hidden, left(st["toast"]) > 0, left(st["reticle"]) > 0, left(st["dev_boxes"]) > 0,
        ])
        changed = looks != self._drawn
        self._drawn = looks
        fading = left(st["reticle"]) > 0 or (0 < left(st["dev_boxes"]) < 1.6 and not boxes_hidden)
        return changed or fading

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
        dev_mode = bool(st.get("dev_mode", False))
        dev_boxes = st.get("dev_boxes")
        hidden_until = float(st.get("dev_boxes_hidden_until", 0.0) or 0.0)

        # 0. Developer / Test Mode Live Virtual Clicking Boxes (drawn underneath pill/toast, 100% click-through)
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

            if isinstance(dev_boxes, dict) and now < float(dev_boxes.get("expires_at", 0.0)):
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

        # 1. Top-right translucent HUD pill
        dev_tag = "  |  DEV BOXES" if dev_mode else ""
        pill_text = f"{status_txt}  |  {npu_badge}  |  {pw_txt}{dev_tag}  |  ^⌥Space Type · ^⌥V Voice · ^⌥D Dev · ^⌥Esc Stop"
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
            cr.set_source_rgba(1.0, 0.25, 0.25, 1.0)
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
