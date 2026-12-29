#!/usr/bin/env python3
"""Push-to-Talk PipeWire microphone recorder + fast local CPU Whisper ASR.

Runs CTranslate2 INT8 (`faster-whisper`) on Zen 5 CPU so it has:
  - 0% NPU conflict (never interrupts XDNA 2 OmniParser v2 or FastFlowLM)
  - 0% GPU conflict (never slows Qwen4 Loom or games on Radeon 8060S)
"""
from __future__ import annotations

import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel


RATE = 16000
LEAD_S = 0.3  # silence put before the recording
FALLBACK_MODEL = "base.en"
WAV_HEADER_BYTES = 44
SILENT_PEAK = 0.004  # about -48 dBFS; a working microphone's own noise is near or above this
CLIPPED_SHARE = 0.02  # above this the microphone gain is distorting speech
# Measured with base.en on the owner's machine: correct commands scored -0.34 or better,
# text invented from noise and hum -0.52 or worse. A small sample, so expect to tune it.
MIN_CONFIDENCE = -0.5
# Short commands such as "Switch screens" can score a little lower than that. Invented text
# rarely starts with one of these words.
MIN_COMMAND_CONFIDENCE = -0.7
COMMAND_WORDS = {
    "open", "launch", "switch", "focus", "close", "minimize", "scroll", "click", "press", "set", "turn", "show",
}

# Names that Whisper otherwise turns into everyday words ("Konsole" -> "console").
VOCABULARY = (
    "Waypilot", "Dolphin", "Konsole", "Chrome", "Firefox", "Steam", "Lemonade", "Antigravity",
    "System Settings", "Downloads", "brightness", "volume",
)
# Keep settings and numbers out of these: on poor audio Whisper copies them, so "Set brightness to
# 60 percent" came out as an example that said "volume" and "50", with a good score.
COMMAND_EXAMPLES = (
    "Open Dolphin. Scroll down. Click Search. Switch to Chrome. Close this window. "
    "Open a new tab. Type hello and press Enter."
)
_EXAMPLE_SENTENCES = {" ".join(re.findall(r"\w+", s.lower())) for s in COMMAND_EXAMPLES.split(".")}


@dataclass
class Transcript:
    text: str = ""
    problem: str = ""  # why text must not be acted on; empty when it can be
    elapsed_ms: float = 0.0
    seconds: float = 0.0
    peak: float = 0.0
    clipped: float = 0.0  # share of samples at full scale
    confidence: float = 0.0
    speech_start: float = 0.0  # seconds into the recording

    @property
    def too_loud(self) -> bool:
        return self.clipped > CLIPPED_SHARE

    @property
    def spoken_problem(self) -> str:
        """The problem without what was heard, which can be nonsense."""
        return re.sub(r' \(heard ".*"\)', "", self.problem)

    def describe(self) -> str:
        return (
            f"{self.seconds:.1f}s audio, peak {self.peak:.3f}, clipped {self.clipped:.1%}, "
            f"confidence {self.confidence:.2f}, {self.elapsed_ms:.0f} ms"
        )


def is_repetitive(text: str) -> bool:
    """True for loops such as "Go. Go. Go. Go." that Whisper makes from hum and noise."""
    words = re.findall(r"\w+", text.lower())
    return len(words) >= 4 and len(set(words)) <= len(words) / 3


def min_confidence(text: str) -> float:
    words = re.findall(r"\w+", text.lower())
    if " ".join(words) in _EXAMPLE_SENTENCES:
        return MIN_CONFIDENCE  # Whisper may repeat its own prompt when it hears only noise
    is_command = bool(words) and words[0] in COMMAND_WORDS and 2 <= len(words) <= 8
    return MIN_COMMAND_CONFIDENCE if is_command else MIN_CONFIDENCE


def read_pcm(wav_path: Path) -> np.ndarray:
    """Load 16-bit mono samples as float32.

    Reads up to the end of the file, because a recorder that was killed leaves a
    header that says the clip is empty.
    """
    raw = wav_path.read_bytes()
    at = raw.find(b"data", 12)
    pcm = raw[at + 8:] if at != -1 else b""
    return np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32) / 32768.0


class PushToTalkRecorder:
    """Starts/stops 16 kHz mono WAV recording via PipeWire `pw-record`."""

    def __init__(self, target: str = "") -> None:
        self.target = target
        self._proc: subprocess.Popen | None = None
        self._wav_path: Path | None = None
        self._start_ts: float = 0.0

    @property
    def is_recording(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start(self) -> Path:
        self.stop()
        fd, name = tempfile.mkstemp(prefix="waypilot-ptt-", suffix=".wav", dir="/dev/shm")
        os.close(fd)
        self._wav_path = Path(name)
        self._start_ts = time.monotonic()
        self._proc = subprocess.Popen(
            [
                "pw-record",
                "--rate", "16000",
                "--channels", "1",
                "--format", "s16",
                *(["--target", self.target] if self.target else []),
                str(self._wav_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return self._wav_path

    def wait_for_audio(self, timeout_s: float = 1.5) -> bool:
        """Wait until the microphone delivers samples. Opening it takes long enough to lose a first word."""
        path = self._wav_path
        deadline = time.monotonic() + timeout_s
        while path is not None and self.is_recording and time.monotonic() < deadline:
            try:
                if path.stat().st_size > WAV_HEADER_BYTES:
                    return True
            except OSError:
                return False
            time.sleep(0.01)
        return False

    def stop(self) -> tuple[Path | None, float]:
        if self._proc is None:
            return None, 0.0
        duration = time.monotonic() - self._start_ts
        try:
            self._proc.send_signal(signal.SIGINT)
            self._proc.wait(timeout=1.5)
        except Exception:
            try:
                self._proc.kill()
                self._proc.wait(timeout=0.5)
            except Exception:
                pass
        self._proc = None
        path = self._wav_path
        self._wav_path = None
        if path and path.is_file() and path.stat().st_size > 100:
            return path, round(duration, 2)
        if path and path.exists():
            path.unlink(missing_ok=True)
        return None, round(duration, 2)


class LocalVoiceASR:
    """Resident faster-whisper transcriber kept warm in memory for instant PTT."""

    def __init__(self, model_name: str = FALLBACK_MODEL, cpu_threads: int = 8, vocabulary: str = "") -> None:
        self.model_name = model_name
        self.cpu_threads = cpu_threads
        extra = [w.strip() for w in vocabulary.split(",") if w.strip()]
        # Whisper leans towards the style and spelling of the text it is told came before.
        self.prompt = f"{COMMAND_EXAMPLES} Names: {', '.join([*extra, *VOCABULARY])}."
        self._model: WhisperModel | None = None
        self._load_lock = threading.Lock()

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def _open(self, name: str) -> WhisperModel:
        return WhisperModel(name, device="cpu", compute_type="int8", cpu_threads=self.cpu_threads)

    def load(self) -> None:
        with self._load_lock:
            if self._model is not None:
                return
            try:
                self._model = self._open(self.model_name)
            except Exception as ex:
                if self.model_name == FALLBACK_MODEL:
                    raise
                print(f"[voice] {self.model_name} is not available ({ex}); using {FALLBACK_MODEL}", flush=True)
                self._model = self._open(FALLBACK_MODEL)
                self.model_name = FALLBACK_MODEL

    def transcribe_wav(self, wav_path: Path) -> Transcript:
        """Also works on a recording that is still being made, up to what has been written so far."""
        return self.transcribe_pcm(read_pcm(wav_path))

    def transcribe_pcm(self, audio: np.ndarray) -> Transcript:
        """Recognize a mono 16 kHz float32 utterance, without saving audio to disk."""
        self.load()
        assert self._model is not None
        t0 = time.perf_counter()
        out = Transcript(seconds=len(audio) / RATE)
        if len(audio):
            out.clipped = float((np.abs(audio) > 0.99).mean())
            audio = audio - float(audio.mean())
            out.peak = float(np.abs(audio).max())
        if out.peak < SILENT_PEAK:
            out.problem = "No sound from the microphone. Check that the right one is selected and not muted."
            return out

        audio = audio * min(20.0, 0.9 / out.peak)  # the speech detector misses quiet voices
        audio = np.concatenate([np.zeros(int(LEAD_S * RATE), dtype=np.float32), audio])
        segments, _info = self._model.transcribe(
            audio,
            language="en",
            beam_size=5,
            initial_prompt=self.prompt,
            condition_on_previous_text=False,
            vad_filter=True,
            vad_parameters={"threshold": 0.5, "min_silence_duration_ms": 500, "speech_pad_ms": 400},
        )
        segs = [seg for seg in segments if seg.text.strip()]
        out.text = " ".join(seg.text.strip() for seg in segs)
        out.elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if not segs:
            out.problem = "No speech detected"
            return out
        out.speech_start = max(0.0, float(getattr(segs[0], "start", 0.0) or 0.0) - LEAD_S)
        out.confidence = min(float(seg.avg_logprob) for seg in segs)
        # Given a clipped or unclear sound, Whisper can invent whole sentences. Nobody
        # speaks faster than about 5 words a second, so longer text was not said.
        if len(out.text.split()) > 5 * out.seconds + 3 or out.confidence < min_confidence(out.text) or is_repetitive(out.text):
            out.problem = f"Didn't catch that (heard \"{out.text[:60]}\"). "
            out.problem += "Your microphone is too loud and distorts: lower its input volume." if out.too_loud else "Please say it again."
        return out


if __name__ == "__main__":
    asr = LocalVoiceASR()
    asr.load()
    print(f"LocalVoiceASR ready (model={asr.model_name}, threads={asr.cpu_threads})")
