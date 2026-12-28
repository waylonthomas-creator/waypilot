"""Test setup: private home/config dirs, stand-ins for hardware-only packages, and
tripwires on every place where Waypilot touches the real desktop."""
from __future__ import annotations

import os
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

# Must happen before any waypilot import: the paths are computed at import time.
_HOME = tempfile.mkdtemp(prefix="waypilot-tests-")
os.environ["HOME"] = _HOME
os.environ["XDG_CONFIG_HOME"] = f"{_HOME}/.config"
os.environ["XDG_CACHE_HOME"] = f"{_HOME}/.cache"
os.environ["XDG_DATA_HOME"] = f"{_HOME}/.local/share"
os.environ["XDG_RUNTIME_DIR"] = _HOME
for _var in ("WAYPILOT_DRY_RUN", "XDNA_DRY_RUN", "WAYPILOT_CDP_URL"):
    os.environ.pop(_var, None)

# Speech models are never loaded here. OCR is used for real where its package is installed.
for _mod in ("faster_whisper", "piper"):
    sys.modules[_mod] = MagicMock()
try:
    import rapidocr_onnxruntime  # noqa: F401
except ImportError:
    sys.modules["rapidocr_onnxruntime"] = MagicMock()

from waypilot import browser_cdp, config, control_bus, desktop_ops, hands, input_ctrl, screen_layout, workflows  # noqa: E402

PAGE = {"id": "tab1", "type": "page", "title": "Example", "url": "https://example.com", "webSocketDebuggerUrl": "ws://fake"}


@pytest.fixture(autouse=True)
def private_state(monkeypatch, tmp_path):
    """Keep the shared /dev/shm files, real input devices, and monitor layout out of the tests."""
    monkeypatch.setattr(control_bus, "CONTROL_PATH", tmp_path / "control.json")
    monkeypatch.setattr(control_bus, "OVERLAY_PATH", tmp_path / "overlay.json")
    monkeypatch.setattr(screen_layout, "FRAME_META", tmp_path / "frame.json")
    monkeypatch.setattr(screen_layout, "_cache", (float("inf"), []))
    monkeypatch.setattr(hands.evdev, "list_devices", lambda: [])


@pytest.fixture
def set_live():
    """Write live_execute (as raw TOML text) into the real config file location."""

    def _set(value: str) -> None:
        config.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        config.CONFIG_PATH.write_text(
            f"[control]\nlive_execute = {value}\n[voice]\ntts_on_voice = false\n", encoding="utf-8"
        )

    yield _set
    config.CONFIG_PATH.unlink(missing_ok=True)


@pytest.fixture
def real_actions(monkeypatch, tmp_path):
    """Record each attempt to act for real instead of performing it."""
    acted: list[str] = []

    class FakeUInput:
        def __init__(self, *_a, **_k):
            acted.append("uinput")

        def write(self, *_a):
            acted.append("uinput")

        def syn(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(input_ctrl, "UInput", FakeUInput)
    monkeypatch.setattr(input_ctrl.InputController, "_wait_for_kwin", lambda *_a: None)
    monkeypatch.setattr(input_ctrl.InputController, "uinput_available", True)

    def fake_popen(cmd, *_a, **_k):
        acted.append(f"popen:{cmd[0]}")
        return MagicMock()

    def fake_run(cmd, *_a, **_k):
        if "setClipboardContents" in cmd or "showDesktop" in cmd or cmd[0] == "wl-copy" or "set-volume" in cmd:
            acted.append(f"run:{cmd[0]}")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def fake_kwin(js, out_file=None):
        if "activeWindow = w" in js:
            acted.append("kwin:focus")
        return True, "1"

    fake_subprocess = SimpleNamespace(Popen=fake_popen, run=fake_run, DEVNULL=-3, STDOUT=-2, PIPE=-1)
    monkeypatch.setattr(desktop_ops, "subprocess", fake_subprocess)
    monkeypatch.setattr(browser_cdp, "subprocess", fake_subprocess)
    monkeypatch.setattr(desktop_ops, "_run_kwin_script", fake_kwin)
    monkeypatch.setattr(desktop_ops, "get_active_window", lambda: {"caption": "Library", "cls": "steam"})
    monkeypatch.setattr(desktop_ops.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(
        desktop_ops, "_scan_desktop_entries", lambda: [{"id": "steam", "name": "Steam", "path": "/x/steam.desktop"}]
    )

    class FakeHttp:
        def __init__(self, *_a, **_k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def get(self, url):
            if "/json/activate" in url or "/json/new" in url:
                acted.append("cdp:tab")
            return MagicMock(status_code=503 if url.endswith("/json/version") else 200)

        put = get

    def fake_cdp_call(_ws, method, params=None, timeout_s=4.0):
        js = (params or {}).get("expression", "")
        if method == "Page.navigate" or "el.click()" in js or "dispatchEvent" in js:
            acted.append(f"cdp:{method}")
        return {"result": {"value": {"ok": True}}}

    monkeypatch.setattr(browser_cdp, "httpx", SimpleNamespace(Client=FakeHttp))
    monkeypatch.setattr(browser_cdp, "_fetch_raw_pages", lambda _base: [PAGE])
    monkeypatch.setattr(browser_cdp, "_cdp_call", fake_cdp_call)

    monkeypatch.setattr(workflows, "WORKFLOWS_PATH", tmp_path / "workflows.json")
    return acted
