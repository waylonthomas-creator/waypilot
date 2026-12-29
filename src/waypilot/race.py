"""`waypilot race`: the same everyday tasks by hand and by voice, timed the same way.

By hand the clock starts at the first movement of the mouse, or at "Go" if only the keyboard is used. By voice it
starts at the first word. Both stop when KDE reports the wanted result, which is checked several times a second.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from waypilot import timeline
from waypilot.config import live_execution_allowed
from waypilot.desktop_ops import get_volume, list_windows
from waypilot.hands import Hands

RESULTS = Path.home() / ".cache" / "waypilot" / "race.jsonl"
LIMIT_S = 60.0


def _front(cls: str, *words: str) -> Callable[[], bool]:
    def check() -> bool:
        active = next((w for w in list_windows() if w.get("active")), {})
        title = str(active.get("caption", "")).lower()
        return cls in str(active.get("cls", "")).lower() and all(w in title for w in words)
    return check


@dataclass(frozen=True)
class Task:
    goal: str
    say: str
    done: Callable[[], bool]


TASKS = [
    Task("Bring the Dolphin file manager to the front", "Open Dolphin", _front("dolphin")),
    Task("Set the volume to 30 percent", "Set the volume to 30 percent", lambda: get_volume()[0] == 30),
    Task("In Chrome, have YouTube search for lo-fi music", "Search YouTube for lo-fi music", _front("chrom", "lo-fi", "youtube")),
    Task("Open Dolphin, and then the Wikipedia website", "Open Dolphin and go to Wikipedia", _front("chrom", "wikipedia")),
    Task("In Chrome, have Wikipedia search for Saturn", "Search Wikipedia for Saturn", _front("chrom", "saturn", "wikipedia")),
]


def wait_for(done: Callable[[], bool], each: Callable[[], None] = lambda: None, limit_s: float = LIMIT_S) -> float | None:
    """The time (since 1970) at which the result was there, or None if it took too long."""
    end = time.monotonic() + limit_s
    while time.monotonic() < end:
        asked = time.time()
        if done():
            return asked
        each()
        time.sleep(0.03)
    return None


def by_hand(task: Task) -> float | None:
    hands = Hands()
    hands.watch()
    go = time.time()
    first: list[float] = []

    def look() -> None:
        if not first and hands.busy():
            first.append(time.time())

    try:
        end = wait_for(task.done, look)
    finally:
        hands.release()
    return None if end is None else round(end - (first[0] if first else go), 2)


def by_voice(task: Task) -> float | None:
    known = set(timeline.read())
    end = wait_for(task.done)
    if end is None:
        return None
    time.sleep(0.5)
    new = [rows for key, rows in timeline.read().items() if key not in known]
    starts = [r["at"] for rows in new for r in rows if r["event"] == "first_word"]
    return round(end - starts[0], 2) if starts else None


def table(rows: list[dict[str, Any]]) -> str:
    out = [f"{'Task':<50} {'By hand':>8} {'Waypilot':>9}"]
    for r in rows:
        cells = ["-" if r[k] is None else f"{r[k]:.1f} s" for k in ("hand_s", "voice_s")]
        out.append(f"{r['task']:<50} {cells[0]:>8} {cells[1]:>9}")
    both = [r for r in rows if r["hand_s"] is not None and r["voice_s"] is not None]
    out.append(f"Waypilot was faster in {sum(r['voice_s'] < r['hand_s'] for r in both)} of {len(both)}.")
    return "\n".join(out)


def main() -> int:
    if not live_execution_allowed():
        print("Real actions are off (live_execute = false), so there is nothing to race. Turn them on first.")
        return 1
    print("Each task is done twice: by hand, then by voice. Come back to this window after each one.\nPress Ctrl+C to stop.\n")
    rows: list[dict[str, Any]] = []
    try:
        for task in TASKS:
            row: dict[str, Any] = {"task": task.goal}
            for key, how, run in (("hand_s", "with mouse and keyboard", by_hand), ("voice_s", f'by saying: "{task.say}"', by_voice)):
                input(f"{task.goal}, {how}.\nPut things back as they were, then press Enter to start. ")
                if task.done():
                    print("That is already done, so it is skipped.\n")
                    row[key] = None
                    continue
                print("Go!")
                row[key] = run(task)
                print("Not finished in time.\n" if row[key] is None else f"{row[key]:.1f} seconds.\n")
            rows.append(row)
    except (KeyboardInterrupt, EOFError):
        print()
    if rows:
        print(table(rows))
        RESULTS.parent.mkdir(parents=True, exist_ok=True)
        with open(RESULTS, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M"), "rows": rows}) + "\n")
    return 0
