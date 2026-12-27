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
import socket
import subprocess
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Gdk", "4.0")
gi.require_version("Gtk4LayerShell", "1.0")
from gi.repository import Gdk, GLib, Gtk, Gtk4LayerShell as LayerShell  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent.parent
# Runs under the system python (for GTK), where the waypilot package is not installed.
sys.path.insert(0, str(ROOT / "src"))
from waypilot.config import live_execution_allowed  # noqa: E402
from waypilot.screen_layout import pick_gdk_monitor  # noqa: E402

VENV_BIN = ROOT / ".venv" / "bin" / "waypilot"
EXEC_PREF_FILE = Path.home() / ".cache" / "waypilot" / "exec_mode"
OVERLAY_PATH = Path("/dev/shm/waypilot-overlay.json")
AGENTD_SOCK = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "waypilot-agentd.sock"


def _send_agentd(payload: dict) -> bool:
    if not AGENTD_SOCK.exists():
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(1.0)
            s.connect(str(AGENTD_SOCK))
            s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
        return True
    except OSError:
        return False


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
    if not live_execution_allowed():
        return False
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
        mon = pick_gdk_monitor(Gdk.Display.get_default())
        if mon is not None:
            LayerShell.set_monitor(win, mon)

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
            if not live_execution_allowed():
                self.live_exec = False
                _sync_btn()
                _toast("Dry-run is locked: live_execute = false in config.toml", level="info")
                entry.grab_focus()
                return
            self.live_exec = not self.live_exec
            _save_exec_pref(self.live_exec)
            _sync_btn()
            entry.grab_focus()

        mode_btn.connect("clicked", _toggle_mode)
        row.append(entry)
        row.append(mode_btn)
        outer.append(row)

        hint = Gtk.Label(label="Qwen4 + XDNA 2 NPU  ·  /dev Boxes  ·  /run <macro>  ·  /reset  ·  '?' dry-run  ·  ⌃⌥Esc Stop")
        hint.add_css_class("hint")
        hint.set_xalign(0.0)
        outer.append(hint)

        win.set_child(outer)

        def _submit(_widget):
            text = entry.get_text().strip()
            win.close()
            self.live_exec = self.live_exec and live_execution_allowed()
            if not text:
                return
            if text.lower() in ("/reset", "reset memory", "/clear"):
                if _send_agentd({"cmd": "reset"}):
                    _toast("Waypilot conversation memory cleared", level="info", duration_s=2.5)
                return
            if text.lower() in ("/dev", "/boxes", "/dev toggle"):
                _send_agentd({"cmd": "dev_toggle", "scan": True, "duration_s": 25.0})
                return
            if text.lower() in ("/scan", "/dev scan"):
                _toast("Scanning screen (XDNA 2 NPU + OCR)...", level="info", duration_s=2.0)
                _send_agentd({"cmd": "dev_scan", "region": "full", "duration_s": 20.0})
                return
            if text.lower() in ("/workflows", "/macros"):
                wf_file = Path.home() / ".config" / "waypilot" / "workflows.json"
                names = []
                if wf_file.is_file():
                    try:
                        names = sorted(json.loads(wf_file.read_text(encoding="utf-8")).keys())
                    except Exception:
                        names = []
                msg = f"Saved macros: {', '.join(names)}" if names else "No saved workflows yet (ask Waypilot to save one!)"
                _toast(msg, level="info", duration_s=5.0)
                return
            if text.lower().startswith("/run "):
                wf_name = text[5:].strip()
                if wf_name:
                    _toast(f"Running workflow '{wf_name}'...", level="info", duration_s=3.0)
                    if not _send_agentd({"cmd": "run_workflow", "name": wf_name, "execute": self.live_exec}):
                        cmd = [str(VENV_BIN), "workflow", "run", wf_name]
                        if self.live_exec:
                            cmd.append("--execute")
                        subprocess.Popen(cmd, env=os.environ.copy(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
                return
            execute = self.live_exec
            if text.startswith("?"):
                execute = False
                text = text[1:].strip()
            if not text:
                return
            mode_lbl = "LIVE" if execute else "DRY-RUN"
            _toast(f"Typed ({mode_lbl}): {text}", level="info", duration_s=5.0)
            if _send_agentd({"cmd": "ask", "goal": text, "execute": execute}):
                return
            cmd = [str(VENV_BIN), "ask", text]
            if execute:
                cmd.insert(2, "--execute")
            log_file = Path.home() / ".cache" / "waypilot" / "last_agent_run.log"
            log_file.parent.mkdir(parents=True, exist_ok=True)
            with open(log_file, "wb") as lf:
                subprocess.Popen(cmd, env=os.environ.copy(), stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)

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
