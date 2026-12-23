#!/usr/bin/env python3
"""Persistent KDE Wayland PipeWire ScreenCast -> /dev/shm frame daemon.

Runs on system Python (/usr/bin/python3, which has PyGObject Gst/Gio/GLib).
Opens a persistent xdg-desktop-portal ScreenCast session (saves restore_token so
KDE only prompts once), decodes frames via GStreamer pipewiresrc, and publishes
the latest RGB frame atomically to /dev/shm/waypilot-frame.{rgb,json}.

Clients (capture.py in any Python/Rust/C++ process) read frames in ~1-3 ms
instead of spawning `spectacle` (~215 ms).
"""
from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path

import gi

gi.require_version("Gst", "1.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib, Gst  # noqa: E402

SHM_DIR = Path("/dev/shm")
META_PATH = SHM_DIR / "waypilot-frame.json"
TOKEN_FILE = Path.home() / ".cache" / "waypilot" / "portal_restore_token"

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_IFACE = "org.freedesktop.portal.Request"


class PortalScreenCastDaemon:
    def __init__(self, source_type: int = 1, max_fps: int = 30) -> None:
        """source_type: 1=MONITOR, 2=WINDOW, 3=MONITOR|WINDOW."""
        self.source_type = source_type
        self.max_fps = max_fps
        self.min_interval = 1.0 / max(1, max_fps)
        self.loop = GLib.MainLoop()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        self.sender_clean = self.bus.get_unique_name().lstrip(":").replace(".", "_")
        self.token_counter = 0
        self.session_handle: str | None = None
        self.pipeline: Gst.Pipeline | None = None
        self.seq = 0
        self.last_write_ts = 0.0
        self._buf_toggle = 0

    def _next_token(self) -> tuple[str, str]:
        self.token_counter += 1
        tok = f"waypilot_{os.getpid()}_{self.token_counter}"
        req_path = f"/org/freedesktop/portal/desktop/request/{self.sender_clean}/{tok}"
        return tok, req_path

    def _call_portal(self, method: str, params: GLib.Variant, on_response) -> None:
        tok, req_path = self._next_token()
        sub_id = [0]

        def _handler(_conn, _sender, _obj_path, _iface, _signal, parameters):
            if sub_id[0]:
                self.bus.signal_unsubscribe(sub_id[0])
                sub_id[0] = 0
            code, results = parameters.unpack()
            on_response(code, results)

        sub_id[0] = self.bus.signal_subscribe(
            PORTAL_BUS, REQUEST_IFACE, "Response", req_path, None,
            Gio.DBusSignalFlags.NONE, _handler,
        )
        self.bus.call_sync(
            PORTAL_BUS, PORTAL_PATH, SCREENCAST_IFACE, method,
            params, None, Gio.DBusCallFlags.NONE, -1, None,
        )

    def start(self) -> None:
        Gst.init(None)
        tok, _ = self._next_token()
        sess_tok = f"waypilot_sess_{os.getpid()}"
        opts = {
            "handle_token": GLib.Variant("s", tok),
            "session_handle_token": GLib.Variant("s", sess_tok),
        }
        # Re-use _call_portal with exact handle_token
        req_path = f"/org/freedesktop/portal/desktop/request/{self.sender_clean}/{tok}"
        sub_id = [0]

        def _on_created(_conn, _sender, _obj_path, _iface, _signal, parameters):
            if sub_id[0]:
                self.bus.signal_unsubscribe(sub_id[0])
                sub_id[0] = 0
            code, results = parameters.unpack()
            if code != 0:
                print(f"[pipewire] CreateSession failed: code={code}", file=sys.stderr, flush=True)
                self.loop.quit()
                return
            self.session_handle = results["session_handle"]
            self._select_sources()

        sub_id[0] = self.bus.signal_subscribe(
            PORTAL_BUS, REQUEST_IFACE, "Response", req_path, None,
            Gio.DBusSignalFlags.NONE, _on_created,
        )
        self.bus.call_sync(
            PORTAL_BUS, PORTAL_PATH, SCREENCAST_IFACE, "CreateSession",
            GLib.Variant("(a{sv})", (opts,)), None, Gio.DBusCallFlags.NONE, -1, None,
        )

    def _select_sources(self) -> None:
        assert self.session_handle is not None
        tok, req_path = self._next_token()
        opts: dict[str, GLib.Variant] = {
            "handle_token": GLib.Variant("s", tok),
            "types": GLib.Variant("u", self.source_type),
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", 2),  # embedded cursor
            "persist_mode": GLib.Variant("u", 2),  # persist until revoked
        }
        if TOKEN_FILE.is_file():
            saved = TOKEN_FILE.read_text(encoding="utf-8").strip()
            if saved:
                opts["restore_token"] = GLib.Variant("s", saved)

        sub_id = [0]

        def _on_selected(_conn, _sender, _obj_path, _iface, _signal, parameters):
            if sub_id[0]:
                self.bus.signal_unsubscribe(sub_id[0])
                sub_id[0] = 0
            code, _results = parameters.unpack()
            if code != 0:
                print(f"[pipewire] SelectSources failed: code={code}", file=sys.stderr, flush=True)
                self.loop.quit()
                return
            self._start_cast()

        sub_id[0] = self.bus.signal_subscribe(
            PORTAL_BUS, REQUEST_IFACE, "Response", req_path, None,
            Gio.DBusSignalFlags.NONE, _on_selected,
        )
        self.bus.call_sync(
            PORTAL_BUS, PORTAL_PATH, SCREENCAST_IFACE, "SelectSources",
            GLib.Variant("(oa{sv})", (self.session_handle, opts)), None,
            Gio.DBusCallFlags.NONE, -1, None,
        )

    def _start_cast(self) -> None:
        assert self.session_handle is not None
        tok, req_path = self._next_token()
        opts = {"handle_token": GLib.Variant("s", tok)}
        sub_id = [0]

        def _on_started(_conn, _sender, _obj_path, _iface, _signal, parameters):
            if sub_id[0]:
                self.bus.signal_unsubscribe(sub_id[0])
                sub_id[0] = 0
            code, results = parameters.unpack()
            if code != 0:
                print(f"[pipewire] Start cancelled/failed: code={code}", file=sys.stderr, flush=True)
                self.loop.quit()
                return
            if "restore_token" in results and results["restore_token"]:
                TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
                TOKEN_FILE.write_text(str(results["restore_token"]), encoding="utf-8")
            streams = results.get("streams", [])
            if not streams:
                print("[pipewire] No streams returned by portal", file=sys.stderr, flush=True)
                self.loop.quit()
                return
            node_id = int(streams[0][0])
            self._open_pipewire_fd(node_id)

        sub_id[0] = self.bus.signal_subscribe(
            PORTAL_BUS, REQUEST_IFACE, "Response", req_path, None,
            Gio.DBusSignalFlags.NONE, _on_started,
        )
        print("[pipewire] Requesting ScreenCast start (approve KDE picker once to save restore token)...", flush=True)
        self.bus.call_sync(
            PORTAL_BUS, PORTAL_PATH, SCREENCAST_IFACE, "Start",
            GLib.Variant("(osa{sv})", (self.session_handle, "", opts)), None,
            Gio.DBusCallFlags.NONE, -1, None,
        )

    def _open_pipewire_fd(self, node_id: int) -> None:
        assert self.session_handle is not None
        res, fd_list = self.bus.call_with_unix_fd_list_sync(
            PORTAL_BUS, PORTAL_PATH, SCREENCAST_IFACE, "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (self.session_handle, {})),
            None, Gio.DBusCallFlags.NONE, -1, None, None,
        )
        fd_idx = res.unpack()[0]
        pw_fd = fd_list.get(fd_idx)
        print(f"[pipewire] Connected! node_id={node_id} fd={pw_fd} -> /dev/shm/waypilot-frame.json", flush=True)
        self._start_gstreamer(pw_fd, node_id)

    def _start_gstreamer(self, pw_fd: int, node_id: int) -> None:
        pipe_desc = (
            f"pipewiresrc fd={pw_fd} path={node_id} do-timestamp=true ! "
            f"videoconvert ! video/x-raw,format=RGB ! "
            f"appsink name=sink emit-signals=true sync=false drop=true max-buffers=1"
        )
        self.pipeline = Gst.parse_launch(pipe_desc)
        sink = self.pipeline.get_by_name("sink")
        sink.connect("new-sample", self._on_sample)
        self.pipeline.set_state(Gst.State.PLAYING)

    def _on_sample(self, sink) -> Gst.FlowReturn:
        now = time.monotonic()
        if now - self.last_write_ts < self.min_interval:
            sink.emit("pull-sample")
            return Gst.FlowReturn.OK
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        caps = sample.get_caps()
        s = caps.get_structure(0)
        width = int(s.get_value("width"))
        height = int(s.get_value("height"))
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            return Gst.FlowReturn.OK
        try:
            # Double-buffered /dev/shm raw RGB write + atomic meta swap
            self._buf_toggle ^= 1
            raw_path = SHM_DIR / f"waypilot-frame-{self._buf_toggle}.rgb"
            raw_path.write_bytes(mapinfo.data)
            self.seq += 1
            self.last_write_ts = now
            meta = {
                "seq": self.seq,
                "ts": time.time(),
                "width": width,
                "height": height,
                "format": "RGB",
                "raw_path": str(raw_path),
            }
            tmp_meta = SHM_DIR / "waypilot-frame.json.tmp"
            tmp_meta.write_text(json.dumps(meta), encoding="utf-8")
            os.replace(tmp_meta, META_PATH)
        finally:
            buf.unmap(mapinfo)
        return Gst.FlowReturn.OK

    def run(self) -> None:
        signal.signal(signal.SIGINT, lambda *_: self.loop.quit())
        signal.signal(signal.SIGTERM, lambda *_: self.loop.quit())
        self.start()
        try:
            self.loop.run()
        finally:
            if self.pipeline is not None:
                self.pipeline.set_state(Gst.State.NULL)


def main() -> None:
    source_type = int(os.environ.get("PW_SOURCE_TYPE", "3"))  # 1=monitor, 2=window, 3=either
    max_fps = int(os.environ.get("PW_MAX_FPS", "30"))
    PortalScreenCastDaemon(source_type=source_type, max_fps=max_fps).run()


if __name__ == "__main__":
    main()
