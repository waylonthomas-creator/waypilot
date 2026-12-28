"""Frame conversion with the real GStreamer, run by a system Python that has its bindings."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

DAEMON_DIR = Path(__file__).resolve().parent.parent / "src" / "waypilot"
HAS_GST = "import gi; gi.require_version('Gst', '1.0'); from gi.repository import Gst; Gst.init(None)"
SCRIPT = """
import sys
sys.path.insert(0, sys.argv[1])
from waypilot.pipewire_capture_daemon import Gst, RgbConverter

Gst.init(None)
conv = RgbConverter()


def frame(width, height, red, green, blue):
    caps = Gst.Caps.from_string(f"video/x-raw,format=BGRx,width={width},height={height},framerate=0/1")
    data = bytes([blue, green, red, 0]) * (width * height)
    return Gst.Sample.new(Gst.Buffer.new_wrapped(data), caps, None, None)


# The size changes when the watched monitor does; 6 pixels need padding at the end of each row.
for w, h, color in [(8, 4, (200, 10, 90)), (8, 4, (1, 2, 3)), (6, 2, (9, 8, 7)), (8, 4, (4, 5, 6))]:
    out = conv.convert(frame(w, h, *color))
    s = out.get_caps().get_structure(0)
    assert (s.get_value("format"), s.get_value("width"), s.get_value("height")) == ("RGB", w, h)
    raw = out.get_buffer().extract_dup(0, out.get_buffer().get_size())
    stride = (w * 3 + 3) & ~3
    assert len(raw) == stride * h, (len(raw), stride, h)
    for y in range(h):
        assert raw[y * stride : y * stride + w * 3] == bytes(color) * w
    assert conv.convert(out) is out
conv.close()
print("converted")
"""


def system_python() -> str | None:
    for exe in ("/usr/bin/python3", "/usr/bin/python3.12"):
        if Path(exe).exists() and subprocess.run([exe, "-c", HAS_GST], capture_output=True).returncode == 0:
            return exe
    return None


def test_frames_are_converted_to_rgb():
    exe = system_python()
    if exe is None:
        pytest.skip("no system Python with GStreamer bindings")
    run = subprocess.run([exe, "-c", SCRIPT, str(DAEMON_DIR.parent)], capture_output=True, text=True, timeout=30)
    assert "converted" in run.stdout, run.stderr
