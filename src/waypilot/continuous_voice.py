"""Opt-in, local voice preview. No agent RPC, desktop controls or screen capture."""
from __future__ import annotations

import os
import queue
import select
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable

import numpy as np

from waypilot.control_bus import is_emergency_stopped, microphone_status, publish_toast, read_overlay, speech_active
from waypilot.voice_asr import RATE, LocalVoiceASR
from waypilot.voice_preview import Preview, accepted_words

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


def record_raw(target: str) -> subprocess.Popen:
    cmd = ["pw-record", "--raw", "--rate", str(RATE), "--channels", "1", "--format", "s16",
           "--latency", "20ms", "--properties", "{ node.dont-reconnect = true }"]
    if target:
        cmd.extend(["--target", target])
    return subprocess.Popen([*cmd, "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)


class Listener:
    """One capture lifetime per toggle. Only the capture worker can publish a result."""

    def __init__(self, asr: LocalVoiceASR, target: str, record: Callable = record_raw) -> None:
        self.asr, self.target, self.record = asr, target, record
        self.session = uuid.uuid4().hex
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.pending: queue.Queue[tuple[int, float, bytes]] = queue.Queue(maxsize=1)
        self.result: queue.SimpleQueue[tuple[int, float, str]] = queue.SimpleQueue()
        self.sequence = 0  # incremented on speech onset, well before the next decode finishes
        self.playing = False

    def _recognize(self) -> None:
        results = self.result
        while not self.stop.is_set():
            try:
                seq, ended, pcm = self.pending.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                if seq != self.sequence:
                    continue
                heard = self.asr.transcribe_pcm(np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768)
                if self.stop.is_set():
                    return
                words = accepted_words(heard)
                if words == "stop listening":
                    self.stop.set()
                    return
                # Resolve follow-ups on the capture thread only after checking freshness.
                if seq == self.sequence:
                    results.put((seq, ended, words))
                del words
                del heard
            except Exception:
                results.put((-1, 0.0, ""))
                return
            finally:
                del pcm

    def _permitted(self) -> bool:
        overlay = read_overlay()
        self.playing = speech_active(overlay)
        mic = overlay.get("mic") or {}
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
            # The daemon may retain this Listener. Detach any unconsumed text
            # even if the decoder is still finishing a clip on its own thread.
            self.result = queue.SimpleQueue()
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
        preview = Preview()
        unresolved = False
        muted = False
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
                if muted != self.playing:
                    muted = self.playing
                    self.sequence += 1
                    gate = Segmenter()
                    buf.clear()
                    preview.clear()
                    unresolved = False
                    message, renew = "", 0
                check = now + 0.1
            if preview.last and now >= preview.until:
                preview.clear()
            if now - last_audio > 2:
                raise TimeoutError
            if select.select([fd], [], [], 0.05)[0]:
                chunk = os.read(fd, FRAME * 8)
                if not chunk:
                    raise EOFError
                last_audio = now
                ready = True
                if not muted:
                    buf.extend(chunk)
                while len(buf) >= FRAME * 2:
                    was_speaking = bool(gate.frames)
                    segment = gate.feed(bytes(buf[:FRAME * 2]))
                    if not was_speaking and gate.frames:
                        if unresolved:
                            # The interrupted clip may have switched subjects.
                            preview.clear()
                            unresolved = False
                        self.sequence += 1
                        message, renew = "", 0
                    if was_speaking and not gate.frames:
                        renew = 0
                    del buf[:FRAME * 2]
                    if segment:
                        unresolved = True
                        try:
                            self.pending.put_nowait((self.sequence, now, segment))
                        except queue.Full:
                            # The latest phrase (especially "stop listening") takes priority.
                            try:
                                self.pending.get_nowait()
                            except queue.Empty:
                                pass  # the recognizer took it
                            self.pending.put_nowait((self.sequence, now, segment))
                        del segment
            while not self.result.empty():
                seq, ended, words = self.result.get_nowait()
                if seq < 0:
                    raise RuntimeError
                if seq == self.sequence and not muted:
                    unresolved = False
                    if now - ended < 3.0:
                        message = preview.describe(words, ended)
                        expires, renew = now + 3.0, 0
                    else:
                        preview.clear()
                del words
            if not self.stop.is_set() and ready and (now >= renew or (message and now >= expires)):
                if now >= expires:
                    message = ""
                status = "Listening"
                if muted:
                    status = "Paused for playback"
                elif gate.frames:
                    status = "Hearing speech"
                elif unresolved:
                    status = "Recognizing…"
                microphone_status(self.session, "Preview · " + (message or status))
                renew = now + 0.6
