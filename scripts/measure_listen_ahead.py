#!/usr/bin/env python3
"""Measures how early a step can start while someone is still talking. Uses synthetic speech (Piper).

Opens no microphone, plays no sound, shows nothing and does nothing: it only prints what would have started.
Each clip is fed to the real recogniser as if it were being recorded. Run: .venv/bin/python scripts/measure_listen_ahead.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
import wave
from pathlib import Path

import numpy as np

from waypilot import listen_ahead
from waypilot.voice_asr import RATE, LocalVoiceASR
from waypilot.voice_tts import LocalVoiceTTS

# (sentence, the step that may start early or '')
CLIPS = [
    ("Open Dolphin and go to youtube dot com and search for cats.", "dolphin"),
    ("Open Chrome and search for the best pizza near me.", "chrome"),
    ("Switch to Konsole, then scroll down.", "konsole"),
    ("Open Firefox and go to Wikipedia.", "firefox"),
    ("Open the terminal and tell me how much memory is free.", "terminal"),
    ("Open Steam and click Library.", "steam"),
    ("Open Dolphin.", ""),
    ("Don't open Chrome and leave everything as it is.", ""),
    ("Set the brightness to sixty percent and open Dolphin.", ""),
    ("Click the delete button and then confirm.", ""),
    ("Close Chrome and open Dolphin.", ""),
    ("Search YouTube for how to open Chrome and Firefox.", ""),
]


def speak(tts: LocalVoiceTTS, text: str) -> np.ndarray:
    path = Path(tempfile.gettempdir()) / f"waypilot-measure-{os.getpid()}.wav"
    try:
        if not tts.synthesize_to_wav(text, path)[0]:
            raise SystemExit("The Piper voice is not available.")
        with wave.open(str(path), "rb") as wav:
            rate, pcm = wav.getframerate(), np.frombuffer(wav.readframes(wav.getnframes()), dtype=np.int16)
    finally:
        path.unlink(missing_ok=True)
    at = np.arange(0, len(pcm), rate / RATE)
    return np.interp(at, np.arange(len(pcm)), pcm).astype(np.int16)


def main() -> int:
    asr, tts = LocalVoiceASR(), LocalVoiceTTS()
    asr.load()
    good, readings = 0, []
    path = Path(tempfile.mkdtemp()) / "growing.wav"
    for text, want in CLIPS:
        pcm = np.concatenate([np.zeros(RATE // 5, np.int16), speak(tts, text), np.zeros(RATE // 5, np.int16)])
        length = len(pcm) / RATE
        began = time.monotonic()

        def hear():
            now = min(length, time.monotonic() - began)
            path.write_bytes(b"\0" * 12 + b"data" + b"\0" * 4 + pcm[: int(now * RATE)].tobytes())
            out = asr.transcribe_wav(path)
            readings.append(out.elapsed_ms)
            return out

        started: list[tuple[float, str]] = []
        listen_ahead.follow(hear, lambda: time.monotonic() - began < length, lambda s: started.append((time.monotonic() - began, s)))
        at, step = started[0] if started else (0.0, "")
        ok = (want in step.lower()) if want else not step
        good += ok
        early = f"started {step!r} at {at:.1f} s, {length - at:.1f} s before the end" if step else "nothing started early"
        print(f"{'ok ' if ok else 'BAD'} {length:4.1f} s  {text}\n      {early}")
    path.unlink(missing_ok=True)
    readings = [r for r in readings if r]
    print(f"\n{good} of {len(CLIPS)} as wanted. One reading takes {np.median(readings):.0f} ms (longest {max(readings):.0f} ms).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
