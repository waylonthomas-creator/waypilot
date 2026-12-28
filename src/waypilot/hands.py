"""Notices when the user takes the mouse, so that Waypilot waits instead of fighting over the pointer.

The devices are only open while a request runs, and are read when Waypilot is about to act, so this costs
nothing in between.
"""
from __future__ import annotations

import re
import time
from collections.abc import Callable

import evdev
from evdev import ecodes as e

# Programs that send on what the user types. Toshy's keyboard (XWayKeyz) says that it has mouse buttons too.
_NOT_HANDS = re.compile("waypilot|xwaykeyz|keyd|ydotool", re.I)
QUIET_S = 0.8  # the user has let go after this long without a movement
SMALL_MOVE = 12  # a bump of the desk is not a hand on the mouse


def _pointers() -> list[evdev.InputDevice]:
    """Every mouse, touchpad and touch screen except Waypilot's own."""
    found = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue
        caps = dev.capabilities()
        keys = caps.get(e.EV_KEY, [])
        touch = e.BTN_TOUCH in keys and any(code == e.ABS_X for code, _info in caps.get(e.EV_ABS, []))
        mouse = e.BTN_LEFT in keys and e.REL_X in caps.get(e.EV_REL, [])
        if (mouse or touch) and not _NOT_HANDS.search(dev.name or ""):
            found.append(dev)
        else:
            dev.close()
    return found


class Hands:
    def __init__(self, find: Callable[[], list[evdev.InputDevice]] = _pointers) -> None:
        self._find = find
        self._devices: list[evdev.InputDevice] = []
        self._last = float("-inf")  # monotonic time of the last movement

    def watch(self) -> None:
        self.release()
        self._last = float("-inf")
        try:
            self._devices = self._find()
        except OSError:
            self._devices = []

    def release(self) -> None:
        for dev in self._devices:
            try:
                dev.close()
            except OSError:
                pass
        self._devices = []

    def busy(self) -> bool:
        """True while the user is moving or clicking."""
        for dev in list(self._devices):
            moved = 0
            try:
                for ev in dev.read():
                    if ev.type == e.EV_REL:
                        moved += abs(ev.value)
                    elif (ev.type == e.EV_KEY and ev.value and ev.code >= e.BTN_MISC) or (ev.type == e.EV_SYN and ev.code == e.SYN_DROPPED):
                        moved += SMALL_MOVE  # a click, a finger on the touchpad, or more movement than fits the queue
                    elif ev.type == e.EV_ABS and ev.code in (e.ABS_X, e.ABS_Y):
                        moved += 1
            except BlockingIOError:
                pass
            except OSError:
                self._devices.remove(dev)
            if moved >= SMALL_MOVE:
                self._last = time.monotonic()
        return time.monotonic() - self._last < QUIET_S

    def wait(self, stopped: Callable[[], bool], on_pause: Callable[[], None]) -> bool:
        """Wait until the user lets go. Returns whether that was necessary."""
        if not self.busy():
            return False
        on_pause()
        while self.busy() and not stopped():
            time.sleep(0.05)
        return True
