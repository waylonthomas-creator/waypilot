#!/usr/bin/env python3
"""Push-to-Talk PipeWire microphone recorder + fast local CPU Whisper ASR.

Runs CTranslate2 INT8 (`faster-whisper` base.en) on Zen 5 CPU so it has:
  - 0% NPU conflict (never interrupts XDNA 2 OmniParser v2 or FastFlowLM)
  - 0% GPU conflict (never slows Qwen4 Loom or games on Radeon 8060S)
  - ~150-300 ms local transcription latency
"""
from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
import wave
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel


class PushToTalkRecorder:
    """Starts/stops 16 kHz mono WAV recording via PipeWire `pw-record`."""

    def __init__(self) -> None:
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
                str(self._wav_path),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return self._wav_path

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

    def __init__(self, model_name: str = "base.en", cpu_threads: int = 8) -> None:
        self.model_name = model_name
        self.cpu_threads = cpu_threads
        self._model: WhisperModel | None = None

    def load(self) -> None:
        if self._model is None:
            self._model = WhisperModel(
                self.model_name,
                device="cpu",
                compute_type="int8",
                cpu_threads=self.cpu_threads,
            )

    def transcribe_wav(self, wav_path: Path) -> tuple[str, float]:
        self.load()
        assert self._model is not None
        t0 = time.perf_counter()
        # Decode 16 kHz mono s16le WAV via stdlib `wave` -> float32 numpy (avoids PyAV overhead/bugs)
        with wave.open(str(wav_path), "rb") as wf:
            pcm = wf.readframes(wf.getnframes())
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        segments, _info = self._model.transcribe(
            audio,
            language="en",
            beam_size=1,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 250},
        )
        text = " ".join(seg.text.strip() for seg in segments if seg.text.strip()).strip()
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        return text, elapsed_ms


if __name__ == "__main__":
    asr = LocalVoiceASR()
    asr.load()
    print(f"LocalVoiceASR ready (model={asr.model_name}, threads={asr.cpu_threads})")
