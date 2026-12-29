"""Local CPU Text-to-Speech (Piper ONNX + PipeWire pw-play) for Waypilot.

Runs strictly on the Zen 5 CPU via ``onnxruntime`` so it NEVER touches
``/dev/accel/accel0`` (XDNA 2 NPU) or the Radeon 8060S GPU (Loom Qwen4).
Playback is non-blocking and instantly interruptible via ``stop_speaking()``
whenever E-STOP (⌃⌥Esc), a new command, or Push-to-Talk starts.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Any

from waypilot.config import CACHE_DIR
from waypilot.control_bus import speech_playback
from waypilot.private_files import atomic_binary

TTS_CACHE_DIR = CACHE_DIR / "tts"
SHM_WAV = Path("/dev/shm/waypilot-tts.wav")


def _clean_for_speech(text: str, max_chars: int = 280) -> str:
    """Strip markdown, code ticks, and noisy URLs so spoken replies sound crisp."""
    t = text.strip()
    t = re.sub(r"```.*?```", " ", t, flags=re.DOTALL)
    t = re.sub(r"`([^`]+)`", r"\1", t)
    # Only the name of the site, and without the punctuation that ends the sentence.
    t = re.sub(r"https?://(?:www\.)?([^\s/?#]+?)(?:[/?#]\S*?)?(?=[.,;:!?)\"']*(?:\s|$))", r"\1", t)
    t = re.sub(r"[*_#~>|]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    if len(t) > max_chars:
        cut = t[:max_chars]
        last_stop = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"))
        t = cut[: last_stop + 1] if last_stop > 60 else cut.rstrip() + "."
    return t


class LocalVoiceTTS:
    """Thread-safe local Piper ONNX TTS speaker with instant interruption."""

    def __init__(self, voice_name: str = "en_US-lessac-medium", cache_dir: Path | None = None) -> None:
        self.voice_name = voice_name
        self.cache_dir = cache_dir or TTS_CACHE_DIR
        self._voice: Any = None
        self._load_lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._gen = 0

    def _model_onnx(self) -> Path:
        return self.cache_dir / f"{self.voice_name}.onnx"

    def _player_cmd(self, wav_path: Path) -> list[str] | None:
        if shutil.which("pw-play"):
            return ["pw-play", str(wav_path)]
        if shutil.which("paplay"):
            return ["paplay", str(wav_path)]
        if shutil.which("aplay"):
            return ["aplay", "-q", str(wav_path)]
        return None

    def ensure_loaded(self) -> bool:
        if self._voice is not None:
            return True
        with self._load_lock:
            if self._voice is not None:
                return True
            try:
                from piper_tts import PiperVoice
                from piper_tts.download_voices import download_voice

                self.cache_dir.mkdir(parents=True, exist_ok=True)
                onnx_path = self._model_onnx()
                if not onnx_path.is_file():
                    download_voice(self.voice_name, self.cache_dir)
                if not onnx_path.is_file():
                    return False
                self._voice = PiperVoice.load(onnx_path)
                return True
            except Exception:
                return False

    def stop_speaking(self) -> None:
        """Immediately halt any active audio playback and cancel queued synthesis."""
        with self._play_lock:
            self._gen += 1
            proc = self._proc
            self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=0.3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def synthesize_to_wav(self, text: str, wav_path: Path = SHM_WAV) -> tuple[bool, float]:
        """Synthesize text into a WAV file on CPU. Returns (ok, synth_ms)."""
        clean = _clean_for_speech(text)
        if not clean:
            return False, 0.0
        if not self.ensure_loaded():
            return False, 0.0
        t0 = time.perf_counter()
        with atomic_binary(wav_path) as stream, wave.open(stream, "wb") as wf:
            self._voice.synthesize_wav(clean, wf)
        return True, round((time.perf_counter() - t0) * 1000.0, 1)

    def speak_async(self, text: str) -> None:
        """Synthesize and play text in a background daemon thread (auto-interrupts prior speech)."""
        clean = _clean_for_speech(text)
        if not clean:
            return
        self.stop_speaking()
        with self._play_lock:
            my_gen = self._gen

        def _worker() -> None:
            try:
                # Each playback owns its audio, even if a newer reply interrupts synthesis.
                with tempfile.TemporaryDirectory(prefix="waypilot-speech-", dir=SHM_WAV.parent) as folder:
                    path = Path(folder) / "reply.wav"
                    ok, _ms = self.synthesize_to_wav(clean, path)
                    if not ok:
                        return
                    cmd = self._player_cmd(path)
                    if not cmd:
                        return
                    with speech_playback():
                        with self._play_lock:
                            if my_gen != self._gen:
                                return
                            self._proc = subprocess.Popen(
                                cmd,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                            )
                            proc = self._proc
                        proc.wait()
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()
