"""An optional, detailed record of what was heard and done, for testing.

Off unless "waypilot trace on" was used, because it holds everything that was said, typed and read from the screen.
It stays on this computer, in a file that only its owner can read. Checked for every request, so nothing needs a restart.
"""
from __future__ import annotations

import time
from pathlib import Path

from waypilot.private_files import private_stream, private_text

SWITCH = Path.home() / ".config" / "waypilot" / "trace"
FILE = Path.home() / ".cache" / "waypilot" / "trace.log"
MAX_BYTES = 5_000_000


def is_on() -> bool:
    try:
        return SWITCH.read_text(encoding="utf-8").strip() == "on"
    except OSError:
        return False


def switch(on: bool) -> None:
    if on:
        SWITCH.parent.mkdir(parents=True, exist_ok=True)
        private_text(SWITCH, "on\n")
    else:
        SWITCH.unlink(missing_ok=True)


def clear() -> None:
    for path in (FILE, FILE.with_suffix(".old")):
        path.unlink(missing_ok=True)


def write(text: str) -> None:
    """Add this to the record if tracing is on. Never fails, because a request must not depend on it."""
    try:
        if not is_on():
            return
        FILE.parent.mkdir(parents=True, exist_ok=True)
        if FILE.is_file() and FILE.stat().st_size > MAX_BYTES:
            FILE.replace(FILE.with_suffix(".old"))
        with private_stream(FILE, append=True) as stream:
            stream.write(f"--- {time.strftime('%Y-%m-%d %H:%M:%S')}\n{text}\n".encode())
    except OSError:
        pass
