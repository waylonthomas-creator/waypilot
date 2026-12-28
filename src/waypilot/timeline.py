"""Notes when each part of a spoken command happened, to measure Waypilot against doing it by hand.

Only times and tool names are kept, never what was said.
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from waypilot.private_files import private_stream

PATH = Path.home() / ".cache" / "waypilot" / "timeline.jsonl"
MAX_BYTES = 500_000


def note(utterance: str, event: str, at: float | None = None, **more: Any) -> None:
    """event: first_word, let_go, heard, act or done. at: seconds since 1970, or now."""
    if not utterance:
        return
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        if PATH.is_file() and PATH.stat().st_size > MAX_BYTES:
            PATH.replace(PATH.with_suffix(".old"))
        with private_stream(PATH, append=True) as fh:
            fh.write((json.dumps({"id": utterance, "event": event, "at": round(at if at is not None else time.time(), 3), **more}) + "\n").encode("utf-8"))
    except OSError:
        pass


def read() -> dict[str, list[dict[str, Any]]]:
    """The events of each command, oldest command first."""
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        lines = PATH.read_text(encoding="utf-8").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            row = json.loads(line)
            out.setdefault(row["id"], []).append(row)
        except (ValueError, KeyError):
            continue
    return out
