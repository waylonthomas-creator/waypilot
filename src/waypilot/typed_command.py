"""Carries out what the user types into the overlay bar.

Standard library only, because the overlay runs under the system Python.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import tempfile
from pathlib import Path

from waypilot.config import live_execution_allowed
from waypilot.control_bus import publish_toast

ROOT = Path(__file__).resolve().parent.parent.parent
VENV_BIN = ROOT / ".venv" / "bin" / "waypilot"
EXEC_PREF_FILE = Path.home() / ".cache" / "waypilot" / "exec_mode"
WORKFLOWS_FILE = Path.home() / ".config" / "waypilot" / "workflows.json"
AGENTD_SOCK = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "waypilot-agentd.sock"


def send_agentd(payload: dict) -> bool:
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


def wants_live() -> bool:
    """The mode for the next typed command. The config's live_execute = false always wins."""
    if not live_execution_allowed():
        return False
    if EXEC_PREF_FILE.is_file():
        return EXEC_PREF_FILE.read_text(encoding="utf-8").strip() == "execute"
    return True


def toggle_live() -> bool:
    """Switch between live and dry run, and return the new mode. The config can lock it to dry run."""
    if not live_execution_allowed():
        return False
    live = not wants_live()
    EXEC_PREF_FILE.parent.mkdir(parents=True, exist_ok=True)
    EXEC_PREF_FILE.write_text("execute" if live else "dry_run", encoding="utf-8")
    return live


def _spawn(args: list[str], stdin: int = subprocess.DEVNULL) -> None:
    try:
        # LD_PRELOAD is only for the overlay's own GTK window.
        env = {k: v for k, v in os.environ.items() if k != "LD_PRELOAD"}
        subprocess.Popen([str(VENV_BIN), *args], env=env, stdin=stdin, stdout=subprocess.DEVNULL,
                         stderr=subprocess.STDOUT, start_new_session=True)
    except OSError as ex:
        publish_toast(f"Could not start Waypilot: {ex}", level="danger")


def spawn_ask(goal: str, live: bool) -> None:
    """Fallback when agentd is down. Keep the request out of argv and persistent logs."""
    try:
        with tempfile.TemporaryFile(dir="/dev/shm") as source:
            source.write(goal.encode("utf-8"))
            source.seek(0)
            _spawn(["ask", *(["--execute"] if live else []), "-"], stdin=source.fileno())
    except OSError:
        publish_toast("Could not pass the request privately to Waypilot.", level="danger")


def _saved_workflows() -> str:
    try:
        names = sorted(json.loads(WORKFLOWS_FILE.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        names = []
    return f"Saved macros: {', '.join(names)}" if names else "No saved workflows yet. Ask Waypilot to save one."


def ask(goal: str, live: bool) -> None:
    live = live and live_execution_allowed()
    if send_agentd({"cmd": "ask", "goal": goal, "execute": live}):
        return
    spawn_ask(goal, live)


def submit(text: str) -> None:
    """Run one line from the type box: a /command, or a request for the assistant."""
    text = text.strip()
    command = text.lower()
    if not text:
        return
    if command in ("/reset", "reset memory", "/clear"):
        if not send_agentd({"cmd": "reset"}):
            publish_toast("Waypilot's assistant is not running", level="danger")
    elif command in ("/dev", "/boxes", "/dev toggle"):
        send_agentd({"cmd": "dev_toggle", "scan": True, "duration_s": 25.0})
    elif command in ("/scan", "/dev scan"):
        publish_toast("Scanning the screen", duration_s=2.0)
        send_agentd({"cmd": "dev_scan", "region": "full", "duration_s": 20.0})
    elif command in ("/workflows", "/macros"):
        publish_toast(_saved_workflows(), level="ok", duration_s=8.0)
    elif command.startswith("/run "):
        name, live = text[5:].strip(), wants_live()
        publish_toast(f"Running {name}", dry_run=not live)
        if not send_agentd({"cmd": "run_workflow", "name": name, "execute": live}):
            _spawn(["workflow", "run", name, *(["--execute"] if live else [])])
    else:
        live = wants_live()
        if text.startswith("?"):
            live, text = False, text[1:].strip()
        if text:
            publish_toast(text, duration_s=30.0, dry_run=not live)
            ask(text, live)
