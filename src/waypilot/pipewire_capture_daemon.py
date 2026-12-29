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
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gst", "1.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib, Gst  # noqa: E402

# Runs under the system python, where the waypilot package is not installed.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from waypilot.bar_view import may_move  # noqa: E402
from waypilot.control_bus import publish_toast, read_overlay  # noqa: E402
from waypilot.monitors import CHOICE_PATH, SHARE_HINT, TOKEN_FILE  # noqa: E402
from waypilot.private_files import private_stream, private_text  # noqa: E402
from waypilot.screen_layout import Frame, find_output, get_outputs  # noqa: E402

SHM_DIR = Path("/dev/shm")
META_PATH = SHM_DIR / "waypilot-frame.json"
TOKEN_BACKUP = TOKEN_FILE.with_suffix(".bak")  # set aside while KDE asks which screens to share

PORTAL_BUS = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_IFACE = "org.freedesktop.portal.ScreenCast"
REQUEST_IFACE = "org.freedesktop.portal.Request"


@dataclass
class Stream:
    """One shared monitor. Only the watched one is written to /dev/shm."""

    info: dict
    name: str | None = None
    size: tuple[int, int] = (0, 0)
    latest: object = None  # newest frame, so that switching works even if this screen is still. RGB once published
    pipeline: object = None


class RgbConverter:
    """Converts single frames, so that only the ones that get published cost CPU time."""

    TIMEOUT_NS = 1_000_000_000

    def __init__(self) -> None:
        self._pipeline = None

    def convert(self, sample):
        """Return the frame as RGB, or None if that failed."""
        if sample.get_caps().get_structure(0).get_value("format") == "RGB":
            return sample
        if self._pipeline is None:
            self._pipeline = Gst.parse_launch(
                "appsrc name=src format=time ! videoconvert ! video/x-raw,format=RGB ! "
                "appsink name=sink sync=false async=false enable-last-sample=false"
            )
            self._pipeline.set_state(Gst.State.PLAYING)
        self._pipeline.get_by_name("src").emit("push-sample", sample)
        rgb = self._pipeline.get_by_name("sink").emit("try-pull-sample", self.TIMEOUT_NS)
        if rgb is None:
            print("[pipewire] could not convert a frame to RGB", file=sys.stderr, flush=True)
            self.close()  # a late result must not be taken for the next frame
        return rgb

    def close(self) -> None:
        if self._pipeline is not None:
            self._pipeline.set_state(Gst.State.NULL)
            self._pipeline = None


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
        self.streams: list[Stream] = []
        self.watched: Stream | None = None
        self._choice_mtime = -1
        self._asked = TOKEN_BACKUP.is_file()  # the user is choosing screens because of a switch
        self.seq = 0
        self.last_write_ts = 0.0
        self._buf_toggle = 0
        self._meta: dict = {}
        self._pending = None  # newest frame not yet written because of the FPS limit
        self._shown: tuple | None = None  # what /dev/shm holds: stream, size, raw picture, and the frame as RGB
        self._meta_lock = threading.Lock()  # GStreamer thread writes frames, main loop writes heartbeats
        self.exit_code = 0
        self._rgb = RgbConverter()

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
            "multiple": GLib.Variant("b", True),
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
                if TOKEN_BACKUP.is_file():
                    # The user declined to share more screens, so go back to what they shared before.
                    TOKEN_BACKUP.replace(TOKEN_FILE)
                    self.exit_code = 1  # systemd restarts the service
                self.loop.quit()
                return
            if "restore_token" in results and results["restore_token"]:
                TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
                private_text(TOKEN_FILE, str(results["restore_token"]))
                TOKEN_BACKUP.unlink(missing_ok=True)
            streams = results.get("streams", [])
            if not streams:
                print("[pipewire] No streams returned by portal", file=sys.stderr, flush=True)
                self.loop.quit()
                return
            for node_id, props in streams:
                info = {"source_type": int(props.get("source_type", 1))}
                if props.get("position") is not None:
                    info["position"] = [int(v) for v in props["position"]]
                print(f"[pipewire] stream: {info}", flush=True)
                stream = Stream(info)
                self.streams.append(stream)
                self._open_pipewire_fd(int(node_id), stream)
            self.watched = self.streams[0]
            self.bus.signal_subscribe(
                PORTAL_BUS, "org.freedesktop.portal.Session", "Closed", self.session_handle, None,
                Gio.DBusSignalFlags.NONE, lambda *_: self._on_stream_lost(None, None),
            )
            GLib.timeout_add(500, self._heartbeat)
            GLib.timeout_add(40, self._tick)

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

    def _open_pipewire_fd(self, node_id: int, stream: Stream) -> None:
        assert self.session_handle is not None
        res, fd_list = self.bus.call_with_unix_fd_list_sync(
            PORTAL_BUS, PORTAL_PATH, SCREENCAST_IFACE, "OpenPipeWireRemote",
            GLib.Variant("(oa{sv})", (self.session_handle, {})),
            None, Gio.DBusCallFlags.NONE, -1, None, None,
        )
        fd_idx = res.unpack()[0]
        pw_fd = fd_list.get(fd_idx)
        print(f"[pipewire] Connected! node_id={node_id} fd={pw_fd} -> /dev/shm/waypilot-frame.json", flush=True)
        self._start_gstreamer(pw_fd, node_id, stream)

    def _start_gstreamer(self, pw_fd: int, node_id: int, stream: Stream) -> None:
        # Frames stay in KWin's own buffers until they are published. KWin offers 2 to 4 of them and
        # drops a frame when none is free, so ask for all 4: we keep one for as long as a screen is still.
        pipe_desc = (
            f"pipewiresrc fd={pw_fd} path={node_id} do-timestamp=true min-buffers=4 ! video/x-raw ! "
            f"appsink name=sink emit-signals=true sync=false drop=true max-buffers=1 enable-last-sample=false"
        )
        pipeline = Gst.parse_launch(pipe_desc)
        pipeline.get_by_name("sink").connect("new-sample", self._on_sample, stream)
        gst_bus = pipeline.get_bus()
        gst_bus.add_signal_watch()
        gst_bus.connect("message::error", self._on_stream_lost)
        gst_bus.connect("message::eos", self._on_stream_lost)
        stream.pipeline = pipeline
        pipeline.set_state(Gst.State.PLAYING)

    def _on_stream_lost(self, _bus, message) -> None:
        detail = message.parse_error()[0].message if message is not None and message.type == Gst.MessageType.ERROR else "stream closed"
        print(f"[pipewire] Screen stream lost: {detail}", file=sys.stderr, flush=True)
        self.exit_code = 1  # systemd restarts the service
        self.loop.quit()

    def _publish_meta(self) -> None:
        """Write the current frame description atomically. Call with _meta_lock held."""
        private_text(META_PATH, json.dumps(self._meta))

    def _heartbeat(self) -> bool:
        """Keep the last frame marked as current while the stream is up.

        KDE sends frames only when something on screen changes. Without this, a still
        screen looked like a dead stream after 2 s, and readers fell back to a slow
        screenshot of all monitors, whose coordinates differ from the stream's.
        """
        with self._meta_lock:
            if self._meta:
                self._meta["ts"] = time.time()
                self._meta["monitors"] = [st.name for st in self.streams if st.name]
                self._publish_meta()
        return True

    def _on_sample(self, sink, stream: Stream) -> Gst.FlowReturn:
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        with self._meta_lock:
            self._identify(stream, sample)
            stream.latest = sample
            if stream is not self.watched:
                return Gst.FlowReturn.OK
            if time.monotonic() - self.last_write_ts < self.min_interval:
                # Too soon to write, but this may be the last frame before the screen goes still.
                self._pending = sample
            else:
                self._publish_sample(sample)
        return Gst.FlowReturn.OK

    @staticmethod
    def _identify(stream: Stream, sample) -> None:
        """Work out which monitor a stream shows, again whenever its size changes.

        The name stays None for "Share full Workspace", which is not a single monitor.
        """
        caps = sample.get_caps().get_structure(0)
        size = (int(caps.get_value("width")), int(caps.get_value("height")))
        if size == stream.size:
            return
        outputs = get_outputs()
        if not outputs:
            return  # KDE did not answer; try again with a later frame
        stream.size = size
        pos = stream.info.get("position")
        kind = "window" if stream.info["source_type"] == 2 else "stream"
        out = find_output(Frame(*size, kind, tuple(pos) if pos else None), outputs)
        stream.name = out.name if out else None
        print(f"[pipewire] {size[0]}x{size[1]} stream is monitor {stream.name}", flush=True)

    def _tick(self) -> bool:
        for stream in self._drop_unusable():
            # Outside the lock: stopping waits for the stream's thread, which may want the lock.
            stream.pipeline.set_state(Gst.State.NULL)
        with self._meta_lock:
            self._apply_choice()
            if self._pending is not None and time.monotonic() - self.last_write_ts >= self.min_interval:
                self._publish_sample(self._pending)
        return True

    def _drop_unusable(self) -> list[Stream]:
        """Forget streams that show no single monitor when real monitors are shared too."""
        with self._meta_lock:
            if not self.streams or any(not st.size[0] for st in self.streams):
                return []
            named = [st for st in self.streams if st.name]
            unusable = [st for st in self.streams if not st.name] if named else []
            if unusable:
                print(f"[pipewire] ignoring {len(unusable)} stream(s) that show no single monitor", flush=True)
                self.streams = named
                if self.watched not in named:
                    self.watched = named[0]
                    self._publish_sample(self.watched.latest)
            if self._asked:
                self._asked = False
                if len(named) < 2:
                    got = f"only {named[0].name}" if named else "the full workspace"
                    publish_toast(f"You shared {got}. To switch screens: {SHARE_HINT}", level="danger", duration_s=20.0)
            return unusable

    def _apply_choice(self) -> None:
        """Watch the monitor that switch_monitor() asked for, once a frame from it exists."""
        try:
            mtime = CHOICE_PATH.stat().st_mtime_ns
            if mtime == self._choice_mtime:
                return
            want = json.loads(CHOICE_PATH.read_text(encoding="utf-8")).get("monitor")
        except (OSError, ValueError):
            return
        if any(st.latest is None for st in self.streams):
            return  # try again when every stream has started
        self._choice_mtime = mtime
        for st in self.streams:
            if st.name == want and st is not self.watched:
                self.watched = st
                self._publish_sample(st.latest)
                print(f"[pipewire] now watching {want}", flush=True)

    @staticmethod
    def _raw_picture(sample) -> bytes | None:
        """A copy of the frame as KWin sent it. Comparing two of them is far cheaper than converting one."""
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            return None
        try:
            return bytes(mapinfo.data)
        finally:
            buf.unmap(mapinfo)

    def _publish_sample(self, sample) -> None:
        """Copy a frame to /dev/shm and point the description at it. Call with _meta_lock held."""
        self._pending = None
        raw = self._raw_picture(sample) if may_move(read_overlay(), time.time()) else None
        if raw is not None and self._shown is not None and self._shown[:3] == (self.watched, self.watched.size, raw):
            # KDE also sends a frame when only the overlay moved, which is hidden from capture.
            self.watched.latest = self._shown[3]  # gives the buffer back to KWin
            self.last_write_ts = time.monotonic()
            return
        sample = self._rgb.convert(sample)
        if sample is None:
            return
        self._shown = (self.watched, self.watched.size, raw, sample)
        self.watched.latest = sample  # gives the buffer back to KWin
        s = sample.get_caps().get_structure(0)
        width = int(s.get_value("width"))
        height = int(s.get_value("height"))
        buf = sample.get_buffer()
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            return
        try:
            # Double-buffered /dev/shm raw RGB write + atomic meta swap
            self._buf_toggle ^= 1
            raw_path = SHM_DIR / f"waypilot-frame-{self._buf_toggle}.rgb"
            with private_stream(raw_path, append=False) as stream:
                stream.write(mapinfo.data)
            self.seq += 1
            self.last_write_ts = time.monotonic()
            wall = time.time()
            self._meta = {
                "seq": self.seq,
                "ts": wall,
                "frame_ts": wall,
                "width": width,
                "height": height,
                "stride": (width * 3 + 3) & ~3,  # GStreamer pads RGB rows to 4 bytes
                "format": "RGB",
                "raw_path": str(raw_path),
                "monitor": self.watched.name,
                "monitors": [st.name for st in self.streams if st.name],
                **self.watched.info,
            }
            self._publish_meta()
        finally:
            buf.unmap(mapinfo)

    def run(self) -> None:
        signal.signal(signal.SIGINT, lambda *_: self.loop.quit())
        signal.signal(signal.SIGTERM, lambda *_: self.loop.quit())
        self.start()
        try:
            self.loop.run()
        finally:
            for stream in self.streams:
                if stream.pipeline is not None:
                    stream.pipeline.set_state(Gst.State.NULL)
            self._rgb.close()
            META_PATH.unlink(missing_ok=True)


def main() -> None:
    source_type = int(os.environ.get("PW_SOURCE_TYPE", "1"))  # 1=monitor, 2=window, 3=either
    max_fps = int(os.environ.get("PW_MAX_FPS", "30"))
    daemon = PortalScreenCastDaemon(source_type=source_type, max_fps=max_fps)
    daemon.run()
    raise SystemExit(daemon.exit_code)


if __name__ == "__main__":
    main()
