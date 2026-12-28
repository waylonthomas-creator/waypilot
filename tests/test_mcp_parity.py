"""MCP see_screen / zoom_region / drag match the built-in assistant.

Runs without the NPU, a Wayland session, or /dev/uinput: the frame, the detector and the pointer are fakes.
"""
from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from evdev import ecodes as e
from mcp import Client
from PIL import Image, ImageDraw

from waypilot import control_bus, desktop_game_mcp
from waypilot.agent_daemon import WarmAgentEngine
from waypilot.reflex_engine import ThreeSpeedOperator
from waypilot.screen_layout import Frame


class FakeDetector:
    model_path = Path("omniparser-icon-640.onnx")
    input_size = (640, 640)

    def __init__(self) -> None:
        self.connects = 0

    def connect(self) -> bool:
        self.connects += 1
        return True

    def detect(self, image, score_threshold=0.3, labels=None):
        return [{"bbox": (100, 200, 140, 240), "score": 0.9, "label": "ui_icon"}], 1.0


class FakePointer:
    def __init__(self, on_release) -> None:
        self.events: list[tuple[int, int, int]] = []
        self.on_release = on_release

    def write(self, etype, code, value) -> None:
        self.events.append((etype, code, value))
        if (etype, code, value) == (e.EV_KEY, e.BTN_LEFT, 0):
            self.on_release()

    def syn(self) -> None:
        pass


def make_frame(color=(30, 30, 40)) -> Image.Image:
    img = Image.new("RGB", (1600, 1000), color)
    ImageDraw.Draw(img).text((700, 480), "Search Amazon", fill="white", font_size=36)
    return img


@pytest.fixture
def op(monkeypatch, tmp_path):
    monkeypatch.setattr(control_bus, "CONTROL_PATH", tmp_path / "control.json")
    monkeypatch.setattr(control_bus, "OVERLAY_PATH", tmp_path / "overlay.json")
    op = ThreeSpeedOperator(zmq_endpoint=None, dry_run=True, repro_root=tmp_path)
    op.parser.detector = FakeDetector()
    op.screen = make_frame()
    monkeypatch.setattr(op.capturer, "_try_pipewire_shm", lambda: (op.screen.copy(), 1.0))
    monkeypatch.setattr(desktop_game_mcp, "_operator", op)
    return op


@pytest.fixture
def live_pointer(op, monkeypatch):
    """Live (not dry-run) input, with the uinput device replaced by a recorder."""
    def react() -> None:
        op.screen = make_frame((200, 200, 200))

    pointer = FakePointer(react)
    op.input.frame = Frame(1600, 1000, "workspace")
    op.input.dry_run = False
    op.input._abs_ui = pointer
    monkeypatch.setattr(op.input, "_ensure_devices", lambda: None)
    return pointer


def call(name, args):
    async def run():
        async with Client(desktop_game_mcp.mcp) as client:
            return await client.call_tool(name, args)
    return asyncio.run(run())


def builtin(op, name, args):
    engine = WarmAgentEngine.__new__(WarmAgentEngine)
    engine.op = op
    engine._clicks = MagicMock(refusal=MagicMock(return_value=None))  # the MCP server has no requests to check against
    return engine._dispatch(name, args)


def without_timings(summary: str) -> str:
    return "\n".join(line for line in summary.splitlines() if "ms" not in line)


@pytest.mark.parametrize("name,args", [
    ("see_screen", {}),
    ("see_screen", {"region": "top"}),
    ("see_screen", {"region": "taskbar"}),
    ("see_screen", {"region": "left_sidebar", "include_ocr": False}),
    ("zoom_region", {"x": 800, "y": 500}),
    ("zoom_region", {"x": 0, "y": 0, "size": 50}),
])
def test_vision_tools_match_builtin(op, name, args):
    expected_text, expected_b64 = builtin(op, name, args)
    expected_elements = op.last_elements
    op.last_elements = []

    res = call(name, args)

    assert not res.is_error
    text, image = res.content
    assert without_timings(text.text) == without_timings(expected_text)
    assert image.type == "image" and image.mime_type == "image/jpeg"
    assert image.data == expected_b64
    Image.open(io.BytesIO(base64.b64decode(image.data))).verify()
    assert op.last_elements == expected_elements


def test_box_ids_are_clickable_and_text_is_read(op):
    text = call("see_screen", {}).content[0].text
    assert "Amazon" in text
    icon = next(el for el in op.last_elements if el.kind == "object")
    res = json.loads(call("click_element", {"element_id": icon.id}).content[0].text)
    assert (res["x"], res["y"], res["dry_run"]) == (120, 220, True)


def test_vision_tools_reconnect_npu(op):
    call("zoom_region", {"x": 10, "y": 10})
    call("see_screen", {})
    assert op.parser.npu_detector_connected and op.parser.detector.connects == 1


def test_unknown_region_is_rejected(op):
    assert call("see_screen", {"region": "nowhere"}).is_error


DRAG = {"x1": 100, "y1": 100, "x2": 500, "y2": 300, "duration_ms": 60}


def test_drag_dry_run_matches_builtin(op):
    res = json.loads(call("drag", DRAG).content[0].text)
    assert res == json.loads(builtin(op, "drag", DRAG)[0])
    assert res["dry_run"] is True and "screen_changed" not in res


def test_live_drag_moves_and_verifies(op, live_pointer):
    res = json.loads(call("drag", DRAG).content[0].text)
    assert res["screen_changed"] is True
    keys = [ev for ev in live_pointer.events if ev[0] == e.EV_KEY]
    assert keys == [(e.EV_KEY, e.BTN_LEFT, 1), (e.EV_KEY, e.BTN_LEFT, 0)]
    assert live_pointer.events[-3:-1] == [(e.EV_ABS, e.ABS_X, 500 * 65536 // 1600), (e.EV_ABS, e.ABS_Y, round(300 * 65536 / 1000))]


def test_emergency_stop_blocks_live_drag(op, live_pointer):
    control_bus.set_emergency_stop(True, "test")
    res = call("drag", DRAG)
    assert res.is_error and live_pointer.events == []
    assert "Emergency stop is active" in res.content[0].text
