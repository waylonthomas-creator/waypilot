#!/usr/bin/env python3
"""Type-to-Control floating GTK4 Layer-Shell command bar (Ctrl+Alt+Space).

Opens a sleek Spotlight-style prompt at top-center of your KDE Wayland screen,
takes exclusive keyboard focus while open, then closes immediately on Enter/Esc
and dispatches your instruction straight to Qwen4-35B-A3B-Uncensored on Loom.

Launch via:
  LD_PRELOAD=/usr/lib/libgtk4-layer-shell.so /usr/bin/python3 src/command_bar.py
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell as LayerShell  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
VENV_PY = ROOT / ".venv" / "bin" / "python"
AGENT_PY = ROOT / "src" / "qwen4_agent.py"
EXEC_PREF_FILE = Path.home() / ".cache" / "waypilot" / "exec_mode"
OVERLAY_PATH = Path("/dev/shm/waypilot-overlay.json")


def _toast(msg: str, level: str = "info", duration_s: float = 4.0) -> None:
    cur = {}
    if OVERLAY_PATH.is_file():
        try:
            cur = json.loads(OVERLAY_PATH.read_text(encoding="utf-8"))
        except Exception:
            cur = {}
    cur["toast"] = {"message": msg[:120], "level": level, "expires_at": time.time() + duration_s}
    tmp = OVERLAY_PATH.with_suffix(".cmd.tmp")
    tmp.write_text(json.dumps(cur), encoding="utf-8")
    os.replace(tmp, OVERLAY_PATH)


def _load_exec_pref() -> bool:
    if EXEC_PREF_FILE.is_file():
        return EXEC_PREF_FILE.read_text(encoding="utf-8").strip() == "execute"
    return True  # live execute enabled by default (Ctrl+Alt+Esc always stops!)


def _save_exec_pref(live: bool) -> None:
    EXEC_PREF_FILE.parent.mkdir(parents=True, exist_ok=True)
    EXEC_PREF_FILE.write_text("execute" if live else "dry_run", encoding="utf-8")


class CommandBarApp(Gtk.Application):
    def __init__(self) -> None:
        super().__init__(application_id="dev.waypilot.commandbar")
        self.live_exec = _load_exec_pref()

    def do_activate(self) -> None:
        css = Gtk.CssProvider()
        css.load_from_string("""
        window, window.background { background-color: transparent; }
        .cmd-box {
            background-color: rgba(16, 20, 28, 0.94);
            border: 1.5px solid rgba(64, 217, 242, 0.78);
            border-radius: 14px;
            padding: 10px 14px;
        }
        entry.cmd-entry {
            background-color: rgba(28, 34, 46, 0.95);
            color: #f4f8ff;
            border: 1px solid rgba(120, 145, 175, 0.35);
            border-radius: 8px;
            font-size: 15px;
            padding: 8px 12px;
            min-width: 540px;
        }
        button.mode-live {
            background-color: rgba(22, 138, 78, 0.92);
            color: #ffffff;
            border-radius: 8px;
            font-weight: bold;
            padding: 6px 12px;
        }
        button.mode-dry {
            background-color: rgba(168, 112, 24, 0.92);
            color: #ffffff;
            border-radius: 8px;
            font-weight: bold;
            padding: 6px 12px;
        }
        label.hint {
            color: rgba(190, 210, 230, 0.78);
            font-size: 11px;
        }
        """)
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        win = Gtk.ApplicationWindow(application=self)
        win.set_decorated(False)
        LayerShell.init_for_window(win)
        LayerShell.set_namespace(win, "waypilot-command-bar")
        LayerShell.set_layer(win, LayerShell.Layer.OVERLAY)
        LayerShell.set_keyboard_mode(win, LayerShell.KeyboardMode.EXCLUSIVE)
        LayerShell.set_anchor(win, LayerShell.Edge.TOP, True)
        LayerShell.set_margin(win, LayerShell.Edge.TOP, 84)

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        outer.add_css_class("cmd-box")

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        entry = Gtk.Entry()
        entry.add_css_class("cmd-entry")
        entry.set_placeholder_text("Type a command for Qwen4-35B-A3B (Enter to run, Esc to cancel)...")

        mode_btn = Gtk.Button()

        def _sync_btn():
            mode_btn.set_label("LIVE EXEC" if self.live_exec else "DRY-RUN")
            mode_btn.remove_css_class("mode-live")
            mode_btn.remove_css_class("mode-dry")
            mode_btn.add_css_class("mode-live" if self.live_exec else "mode-dry")

        _sync_btn()

        def _toggle_mode(_btn):
            self.live_exec = not self.live_exec
            _save_exec_pref(self.live_exec)
            _sync_btn()
            entry.grab_focus()

        mode_btn.connect("clicked", _toggle_mode)
        row.append(entry)
        row.append(mode_btn)
        outer.append(row)

        hint = Gtk.Label(label="Qwen4-35B-A3B-Uncensored + XDNA 2 NPU  ·  Prefix '?' for dry-run  ·  ⌃⌥Esc (Ctrl+Win+Esc) = Instant E-Stop")
        hint.add_css_class("hint")
        hint.set_xalign(0.0)
        outer.append(hint)

        win.set_child(outer)

        def _submit(_widget):
            text = entry.get_text().strip()
            win.close()
            if not text:
                return
            execute = self.live_exec
            if text.startswith("?"):
                execute = False
                text = text[1:].strip()
            if not text:
                return
            mode_lbl = "LIVE" if execute else "DRY-RUN"
            _toast(f"Typed ({mode_lbl}): {text}", level="info", duration_s=5.0)
            cmd = [str(VENV_PY), str(AGENT_PY), text]
            if execute:
                cmd.insert(2, "--execute")
            env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
            log_file = Path.home() / ".cache" / "waypilot" / "last_agent_run.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with open(log_file, "wb") as lf:
                subprocess.Popen(cmd, env=env, stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)

        entry.connect("activate", _submit)

        key_ctrl = Gtk.EventControllerKey()

        def _on_key(_ctrl, keyval, _keycode, _state):
            if keyval == Gdk.KEY_Escape:
                win.close()
                return True
            return False

        key_ctrl.connect("key-pressed", _on_key)
        win.add_controller(key_ctrl)

        win.present()
        GLib.idle_add(lambda: (entry.grab_focus(), False)[1])


if __name__ == "__main__":
    CommandBarApp().run(None)
