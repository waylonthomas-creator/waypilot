"""Unix socket IPC client and server loop for `waypilot-agentd`."""
from __future__ import annotations

import json
import os
import signal
import socket
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from waypilot.control_bus import is_dev_overlay_enabled, publish_toast, set_dev_overlay

SOCKET_PATH = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")) / "waypilot-agentd.sock"


def _socket_path() -> Path:
    mod = sys.modules.get("waypilot.agent_daemon")
    return getattr(mod, "SOCKET_PATH", SOCKET_PATH) if mod is not None else SOCKET_PATH


def send_daemon_request(payload: dict[str, Any], timeout_s: float = 120.0, wait_reply: bool = True) -> dict[str, Any] | None:
    """Send a JSON command to waypilot-agentd over Unix socket. Returns None if daemon offline."""
    sock_path = _socket_path()
    if not sock_path.exists():
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(timeout_s)
            s.connect(str(sock_path))
            s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            if not wait_reply:
                return {"ok": True, "dispatched": True}
            chunks: list[bytes] = []
            while True:
                data = s.recv(65536)
                if not data:
                    break
                chunks.append(data)
                if b"\n" in data:
                    break
            raw = b"".join(chunks).decode("utf-8").strip()
            return json.loads(raw) if raw else {"ok": False, "error": "empty reply"}
    except OSError:
        return None


def serve_forever(engine_factory: Callable[[], Any]) -> None:
    engine = engine_factory()
    sock_path = _socket_path()
    sock_path.unlink(missing_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    os.chmod(sock_path, 0o600)
    srv.listen(16)
    srv.settimeout(0.5)

    stop_flag = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop_flag.set())
    signal.signal(signal.SIGTERM, lambda *_: stop_flag.set())

    print(f"[agentd] Waypilot warm daemon listening on {sock_path}", flush=True)
    print(f"[agentd] model={engine.cfg.llm.model} npu_connected={engine.op.parser.npu_detector_connected}", flush=True)

    def _handle_conn(conn: socket.socket) -> None:
        try:
            conn.settimeout(10.0)
            buf = b""
            while b"\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            if not buf.strip():
                return
            req = json.loads(buf.decode("utf-8").strip())
            cmd = req.get("cmd")
            if cmd == "ping":
                reply = {
                    "ok": True,
                    "busy": engine._busy,
                    "turns_in_memory": len(engine.messages) - 1,
                    "npu_connected": engine.op.parser.npu_detector_connected,
                    "model": engine.cfg.llm.model,
                }
            elif cmd == "reset":
                engine.reset_memory()
                publish_toast("Conversation forgotten", level="ok", duration_s=2.5)
                reply = {"ok": True}
            elif cmd == "cancel":
                engine.cancel()
                reply = {"ok": True}
            elif cmd == "say":
                if engine.cfg.voice.tts_on_voice:
                    engine.tts.speak_async(str(req.get("text", "")))
                reply = {"ok": True}
            elif cmd == "listen":
                engine.listen(bool(req.get("on", True)))
                reply = {"ok": True}
            elif cmd == "early":
                reply = engine.run_early(str(req.get("step", "")), str(req.get("utterance", "")), bool(req.get("execute", False)))
            elif cmd == "stop_tts":
                engine.stop_tts()
                reply = {"ok": True}
            elif cmd == "dev_toggle":
                wanted = req.get("enabled")
                new_state = (not is_dev_overlay_enabled()) if wanted is None else bool(wanted)
                set_dev_overlay(new_state, clear_boxes=not new_state)
                scan_res = None
                if new_state and req.get("scan", True):
                    scan_res = engine.dev_scan(region=str(req.get("region", "full")), duration_s=float(req.get("duration_s", 20.0)))
                reply = {"ok": True, "dev_mode": new_state, "scan": scan_res}
            elif cmd == "dev_scan":
                reply = engine.dev_scan(
                    region=str(req.get("region", "full")),
                    duration_s=float(req.get("duration_s", 15.0)),
                    include_ocr=bool(req.get("include_ocr", True)),
                )
            elif cmd == "run_workflow":
                reply = engine.run_saved_workflow(
                    name=str(req.get("name", "")),
                    execute=bool(req.get("execute", False)),
                )
            elif cmd == "ask":
                reply = engine.run_goal(
                    goal=str(req.get("goal", "")),
                    execute=bool(req.get("execute", False)),
                    max_turns=req.get("max_turns"),
                    from_voice=bool(req.get("from_voice", False)),
                    utterance=str(req.get("utterance", "")),
                )
            else:
                reply = {"ok": False, "error": f"unknown cmd: {cmd!r}"}
            try:
                conn.sendall((json.dumps(reply) + "\n").encode("utf-8"))
            except OSError:
                pass
        except Exception as ex:
            try:
                conn.sendall((json.dumps({"ok": False, "error": str(ex)}) + "\n").encode("utf-8"))
            except OSError:
                pass
        finally:
            conn.close()

    try:
        while not stop_flag.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            threading.Thread(target=_handle_conn, args=(conn,), daemon=True).start()
    finally:
        srv.close()
        sock_path.unlink(missing_ok=True)
