"""Choose which monitor Waypilot watches.

The capture daemon can hold a stream for every monitor that the user shared, and publishes
the one named in CHOICE_PATH. A monitor that was not shared needs the KDE prompt once.
"""
from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Any

from waypilot import screen_layout
from waypilot.config import DEFAULT_PROJECT_ROOT
from waypilot.control_bus import publish_toast
from waypilot.private_files import private_text
from waypilot.screen_layout import Output, find_output, get_outputs, read_stream_frame

CHOICE_PATH = Path("/dev/shm/waypilot-monitor.json")
TOKEN_FILE = Path.home() / ".cache" / "waypilot" / "portal_restore_token"
START_CAPTURE = DEFAULT_PROJECT_ROOT / "scripts" / "start_pipewire_capture.sh"

SHARE_HINT = (
    "tick each monitor once (a double-click shares only that one), leave 'Share full Workspace' unticked, "
    "and keep 'Allow the application to do this without asking next time' ticked."
)

BUILT_IN_PREFIXES = ("eDP", "LVDS", "DSI")
BUILT_IN_WORDS = ("built-in", "builtin", "built in", "internal", "laptop", "tablet", "main device")
OTHER_WORDS = ("other", "second", "next", "external", "different")


def is_built_in(out: Output) -> bool:
    return out.name.startswith(BUILT_IN_PREFIXES)


def match_monitor(query: str, outputs: list[Output], current: Output | None) -> Output | None:
    """Find the monitor meant by a connector name or words such as 'tablet', 'HDMI' or 'other'."""
    q = query.strip().lower()
    for out in outputs:
        if out.name.lower() in q:
            return out
    built_in = [o for o in outputs if is_built_in(o)]
    external = [o for o in outputs if not is_built_in(o)]
    if any(w in q for w in BUILT_IN_WORDS):
        return built_in[0] if len(built_in) == 1 else None
    if q:
        by_kind = [o for o in outputs if o.name.lower().split("-")[0] in q.replace("displayport", "dp").split()]
        if len(by_kind) == 1:
            return by_kind[0]
    if "external" in q and len(external) == 1:
        return external[0]
    others = [o for o in outputs if current is None or o.name != current.name]
    if (not q or any(w in q for w in OTHER_WORDS)) and current is not None and len(others) == 1:
        return others[0]
    return None


def _capture_meta() -> dict[str, Any]:
    try:
        return json.loads(screen_layout.FRAME_META.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def is_shared(name: str) -> bool:
    """False if watching this monitor would first make KDE ask the user."""
    return name in (_capture_meta().get("monitors") or [])


def _choose(name: str) -> None:
    private_text(CHOICE_PATH, json.dumps({"monitor": name}))


def _ask_to_share() -> None:
    """Restart the capture so that KDE asks again. The daemon puts the old choice back if the user cancels."""
    if TOKEN_FILE.is_file():
        TOKEN_FILE.replace(TOKEN_FILE.with_suffix(".bak"))
    subprocess.Popen(
        [str(START_CAPTURE)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
    )


def switch_monitor(query: str = "other", timeout_s: float = 2.0) -> dict[str, Any]:
    """Watch another monitor. Changes only what Waypilot sees, so it also works in dry run."""
    outputs = get_outputs(max_age_s=0.0)
    names = [o.name + (" (built-in)" if is_built_in(o) else "") for o in outputs]
    if len(outputs) < 2:
        return {"ok": False, "error": "Only one monitor was found, so there is nothing to switch to", "monitors": names}
    frame = read_stream_frame()
    current = find_output(frame, outputs) if frame else None
    target = match_monitor(query, outputs, current)
    if target is None:
        return {"ok": False, "error": f"No single monitor matches {query!r}. Use one of these names.", "monitors": names}
    if current is not None and target.name == current.name:
        return {"ok": True, "watching": target.name, "already": True, "monitors": names}

    shared = is_shared(target.name)
    _choose(target.name)
    if not shared:
        publish_toast(f"In the KDE window: {SHARE_HINT}", level="info", duration_s=30.0)
        _ask_to_share()
        return {
            "ok": False,
            "needs_user": True,
            "error": (
                f"{target.name} is not shared with Waypilot yet. KDE is asking now. Tell the user this, then stop: "
                f"{SHARE_HINT}"
            ),
        }
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if _capture_meta().get("monitor") == target.name:
            return {"ok": True, "watching": target.name, "monitors": names}
        time.sleep(0.03)
    return {"ok": False, "error": f"The capture service did not switch to {target.name}. Restart Waypilot."}
