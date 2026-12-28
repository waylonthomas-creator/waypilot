"""Opt-in, local voice preview. No agent RPC, desktop controls or screen capture."""
from __future__ import annotations

import os
import queue
import re
import select
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable

import numpy as np

from waypilot import quick_commands
from waypilot.control_bus import is_emergency_stopped, microphone_status, publish_toast, read_overlay
from waypilot.desktop_ops import APP_ALIASES
from waypilot.voice_asr import RATE, LocalVoiceASR

FRAME = RATE // 50  # 20 ms, mono signed 16-bit PCM
QUIET_FRAMES = 20
MAX_FRAMES = 15 * 50


class Segmenter:
    """A cheap energy gate before Whisper's speech detector. Drop overlong speech as a unit."""

    def __init__(self) -> None:
        self.lead: deque[bytes] = deque(maxlen=16)
        self.frames: list[bytes] = []
        self.loud = self.quiet = 0
        self.overflow = False
        self.noise = 0.001

    def feed(self, frame: bytes) -> bytes | None:
        samples = np.frombuffer(frame, dtype="<i2").astype(np.float32)
        rms = float(np.sqrt(np.mean(samples * samples))) / 32768
        voiced = rms >= max(0.004, self.noise * 3)
        self.quiet = 0 if voiced else min(QUIET_FRAMES, self.quiet + 1)
        if self.overflow:
            if self.quiet >= QUIET_FRAMES:
                self.overflow = False
            return None
        if not self.frames:
            self.lead.append(frame)
            if not voiced:
                self.noise += (rms - self.noise) * 0.04
            self.loud = self.loud + 1 if voiced else 0
            if self.loud >= 3:
                self.frames = list(self.lead)
                self.lead.clear()
            return None
        self.frames.append(frame)
        self.loud += int(voiced)
        if self.quiet >= QUIET_FRAMES:
            result = b"".join(self.frames) if self.loud >= 6 else None
            self.frames.clear()
            self.loud = 0
            return result
        if len(self.frames) >= MAX_FRAMES:
            self.frames.clear()
            self.loud = 0
            self.overflow = True
        return None


class Preview:
    """Emit only recognized intents, never an arbitrary transcript. No real setting is read or changed."""

    def __init__(self) -> None:
        self.setting = ""
        self.until = 0.0

    def describe(self, text: str, now: float) -> str:
        words = re.sub(r"[.!?]+$", "", text.strip().lower())
        level = quick_commands.parse_level(text)
        if self.setting and now < self.until and words in ("a little lower", "a little higher", "a bit lower", "a bit higher"):
            level = {"setting": self.setting, "change": -5 if words.endswith("lower") else 5}
        self.setting = ""
        if level:
            self.setting = level["setting"]
            self.until = now + 8
            value = f"{level['percent']}%" if "percent" in level else f"{level['change']:+d} points"
            return f"{self.setting.title()} {value}"
        app = quick_commands.parse_app(text)
        if app and app[0] in APP_ALIASES:
            name = "Konsole" if app[0] == "console" else app[0].title()
            return ("Open " if app[1] else "Switch to ") + name
        return ""


def _record(target: str) -> subprocess.Popen:
    cmd = ["pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16",
           "--latency", "20ms", "--properties", "{ node.dont-reconnect = true }"]
    if target:
        cmd.extend(["--target", target])
    return subprocess.Popen([*cmd, "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)


class Listener:
    """One capture lifetime per toggle. Only the capture worker can publish a result."""

    def __init__(self, asr: LocalVoiceASR, target: str, record: Callable = _record) -> None:
        self.asr, self.target, self.record = asr, target, record
        self.session = uuid.uuid4().hex
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.pending: queue.Queue[bytes] = queue.Queue(maxsize=1)
        self.result: queue.SimpleQueue[str] = queue.SimpleQueue()

    def _recognize(self) -> None:
        preview = Preview()
        while not self.stop.is_set():
            try:
                pcm = self.pending.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                heard = self.asr.transcribe_pcm(np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768)
                if self.stop.is_set():
                    return
                if not heard.problem and re.fullmatch(r"stop listening[.!?]*", heard.text.strip(), re.I):
                    self.stop.set()
                    return
                self.result.put("" if heard.problem else preview.describe(heard.text, time.monotonic()))
                del heard
            except Exception:
                self.result.put("error")
                return
            finally:
                del pcm

    def _permitted(self) -> bool:
        mic = read_overlay().get("mic") or {}
        if self.stop.is_set() or is_emergency_stopped() or mic.get("mute"):
            return False
        if mic.get("session") != self.session:
            return False
        return 0 <= time.time() - mic.get("visible_at", 0) < 1.5

    def _run(self) -> None:
        proc = None
        error = ""
        try:
            microphone_status(self.session, "Starting microphone…")
            deadline = time.monotonic() + 2
            while not self._permitted():
                mic = read_overlay().get("mic") or {}
                if self.stop.wait(0.05) or mic.get("mute") or is_emergency_stopped():
                    return
                if time.monotonic() > deadline:
                    error = "Microphone off. Check the overlay and screen lock."
                    return
            proc = self.record(self.target)
            threading.Thread(target=self._recognize, daemon=True).start()
            self._capture(proc.stdout.fileno())
        except Exception:
            error = "Voice preview stopped. Check the microphone and speech model."
        finally:
            self.stop.set()
            if proc is not None:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.25)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                proc.stdout.close()
            try:
                self.pending.get_nowait()
            except queue.Empty:
                pass
            microphone_status(self.session, "")
            if error and not is_emergency_stopped():
                publish_toast(error, level="danger")

    def _capture(self, fd: int) -> None:
        gate = Segmenter()
        buf = bytearray()
        last_audio = time.monotonic()
        suspend_offset = time.clock_gettime(time.CLOCK_BOOTTIME) - last_audio
        renew = check = expires = 0.0
        message = ""
        ready = False
        while not self.stop.is_set():
            now = time.monotonic()
            if now >= check:
                if time.clock_gettime(time.CLOCK_BOOTTIME) - now - suspend_offset > 0.25 or not self._permitted():
                    return
                check = now + 0.1
            if now - last_audio > 2:
                raise TimeoutError
            if select.select([fd], [], [], 0.05)[0]:
                chunk = os.read(fd, FRAME * 8)
                if not chunk:
                    raise EOFError
                last_audio = now
                buf.extend(chunk)
                ready = True
                while len(buf) >= FRAME * 2:
                    segment = gate.feed(bytes(buf[:FRAME * 2]))
                    del buf[:FRAME * 2]
                    if segment:
                        try:
                            self.pending.put_nowait(segment)
                        except queue.Full:
                            # The latest phrase (especially "stop listening") takes priority.
                            try:
                                self.pending.get_nowait()
                            except queue.Empty:
                                pass  # the recognizer took it
                            self.pending.put_nowait(segment)
                        del segment
            while not self.result.empty():
                result = self.result.get_nowait()
                if result == "error":
                    raise RuntimeError
                message, expires, renew = result, now + 3.0, 0
            if not self.stop.is_set() and ready and (now >= renew or (message and now >= expires)):
                if now >= expires:
                    message = ""
                microphone_status(self.session, "Preview · " + (message or "Listening"))
                renew = now + 0.6
