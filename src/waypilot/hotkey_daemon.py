#!/usr/bin/env python3
"""Global Wayland Hotkey + Push-to-Talk Voice + Type-to-Control + 45s Ring Daemon.

Toshy (macOS shortcuts via xwaykeyz) aware!
On a PC laptop with Toshy, pressing macOS Control (⌃ = physical Left Ctrl) +
Option (⌥ = physical Left Win) emits:
  - GUI apps:  KEY_LEFTMETA + KEY_LEFTALT
  - Terminals: KEY_LEFTCTRL + KEY_LEFTALT
This daemon matches both cleanly (and excludes KEY_RIGHTCTRL = Cmd) so there are
ZERO conflicts with Toshy (Cmd+Space, Ctrl+Space, Cmd+Opt+R) or KDE shortcuts.

Hotkeys (macOS ⌃⌥ = physical Left Ctrl + Left Win):
  ⌃⌥Space      -> TYPE-TO-CONTROL floating Spotlight command bar
  Hold ⌃⌥V     -> PUSH-TO-TALK voice control (~160 ms local Zen 5 Whisper -> Qwen4)
  ⌃⌥Esc        -> INSTANT EMERGENCY STOP (blocks all agent uinput in <1 ms)
  ⌃⌥R          -> RESUME operator (clears emergency stop)
  ⌃⌥B          -> BOOKMARK last 45s of live PipeWire frames + inputs to repro_bundles/
  ⌃⌥N          -> TOGGLE NPU mode (Option B OmniParser <-> Option A FastFlowLM)
"""
from __future__ import annotations

import os
import selectors
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import evdev
from evdev import ecodes as e

from waypilot.agent_daemon import send_daemon_request
from waypilot.capture import ScreenCapturer, compute_frame_delta
from waypilot.config import live_execution_allowed, load_config
from waypilot.control_bus import (
    is_dev_overlay_enabled,
    is_emergency_stopped,
    publish_npu_badge,
    publish_toast,
    set_dev_overlay,
    set_emergency_stop,
)
from waypilot.ring_buffer import DebugRingBuffer
from waypilot.voice_asr import LocalVoiceASR, PushToTalkRecorder

_CFG = load_config()
ROOT = _CFG.paths.project_root
REPRO_ROOT = _CFG.paths.repro_dir
NPU_MODE_SCRIPT = ROOT / "scripts" / "npu_mode.sh"
COMMAND_BAR_PY = Path(__file__).resolve().parent / "command_bar.py"
WAYPILOT_BIN = ROOT / ".venv" / "bin" / "waypilot"
EXEC_PREF_FILE = Path.home() / ".cache" / "waypilot" / "exec_mode"
LAYER_SO = "/usr/lib/libgtk4-layer-shell.so"

# Toshy macOS Control (⌃ = physical Left Ctrl -> KEY_LEFTMETA in GUI, KEY_LEFTCTRL in Terminals)
# + Option (⌥ = physical Left Win -> KEY_LEFTALT). Exclude KEY_RIGHTCTRL (macOS Cmd).
MAC_CTRL_CODES = {e.KEY_LEFTMETA, e.KEY_LEFTCTRL}
MAC_OPT_CODES = {e.KEY_LEFTALT}
MAC_CMD_CODES = {e.KEY_RIGHTCTRL}


def notify(title: str, body: str, urgency: str = "normal") -> None:
    if shutil.which("notify-send"):
        try:
            subprocess.Popen(
                ["notify-send", "-u", urgency, "-t", "3500", title, body],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass


def _detect_wayland_display() -> str:
    if os.environ.get("WAYLAND_DISPLAY"):
        return os.environ["WAYLAND_DISPLAY"]
    rdir = Path(os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"))
    for p in sorted(rdir.glob("wayland-*")):
        if not p.name.endswith(".lock"):
            return p.name
    return "wayland-0"


def _want_live_execute() -> bool:
    if not live_execution_allowed():
        return False
    if EXEC_PREF_FILE.is_file():
        return EXEC_PREF_FILE.read_text(encoding="utf-8").strip() == "execute"
    return True


class SkydiveHotkeyDaemon:
    def __init__(self, ring_fps: float = 2.0) -> None:
        self.ring_fps = ring_fps
        self.ring = DebugRingBuffer(max_seconds=45.0, max_entries=120, jpeg_quality=65)
        self.ring_lock = threading.Lock()
        self.recent_keys: deque[dict] = deque(maxlen=200)
        self.stop_event = threading.Event()
        self.pressed: set[int] = set()
        self._last_trigger: dict[str, float] = {}
        self._npu_toggle_lock = threading.Lock()
        self.recorder = PushToTalkRecorder()
        self.asr = LocalVoiceASR(model_name=_CFG.voice.whisper_model, cpu_threads=_CFG.voice.cpu_threads)
        self._ptt_active = False

    def _debounced(self, name: str, cooldown_s: float = 0.6) -> bool:
        now = time.monotonic()
        if now - self._last_trigger.get(name, 0.0) < cooldown_s:
            return False
        self._last_trigger[name] = now
        return True

    def _background_ring_worker(self) -> None:
        cap = ScreenCapturer(max_shm_age_s=2.0)
        prev_img = None
        last_badge_check = 0.0
        interval = 1.0 / max(0.5, self.ring_fps)

        while not self.stop_event.is_set():
            t0 = time.monotonic()
            pw = cap._try_pipewire_shm()
            if pw is not None:
                img, _ms = pw
                delta = compute_frame_delta(prev_img, img)
                prev_img = img
                with self.ring_lock:
                    keys_snap = list(self.recent_keys)
                    self.recent_keys.clear()
                    self.ring.record(
                        image=img,
                        elements=[],
                        frame_delta=delta,
                        action={"physical_keys": keys_snap} if keys_snap else None,
                        note="bg_pipewire",
                    )

            if t0 - last_badge_check > 4.0:
                last_badge_check = t0
                publish_npu_badge(self._detect_npu_badge())

            elapsed = time.monotonic() - t0
            self.stop_event.wait(max(0.05, interval - elapsed))
        cap.close()

    def _detect_npu_badge(self) -> str:
        try:
            import urllib.request
            with urllib.request.urlopen("http://127.0.0.1:52625/v1/models", timeout=0.3) as r:
                if r.status == 200:
                    mfile = Path.home() / ".cache" / "flm-serve" / "flm.model"
                    m = mfile.read_text(encoding="utf-8").strip() if mfile.is_file() else "FLM"
                    return f"Opt-A: {m}"
        except Exception:
            pass
        try:
            import socket
            with socket.create_connection(("127.0.0.1", 5555), timeout=0.2):
                return "Opt-B: XDNA2 Sidecar"
        except Exception:
            pass
        return "NPU: Idle"

    def _launch_command_bar(self) -> None:
        env = {
            **os.environ,
            "LD_PRELOAD": LAYER_SO,
            "WAYLAND_DISPLAY": _detect_wayland_display(),
            "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"),
        }
        subprocess.Popen(
            ["/usr/bin/python3", str(COMMAND_BAR_PY)],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    def _dispatch_qwen4(self, goal: str, source_label: str, from_voice: bool = False) -> None:
        if is_emergency_stopped():
            publish_toast("Blocked: E-STOP active (⌃⌥R to resume)", level="danger", duration_s=3.5)
            return
        execute = _want_live_execute()
        mode_lbl = "LIVE" if execute else "DRY-RUN"
        publish_toast(f"{source_label} ({mode_lbl}): {goal}", level="info", duration_s=5.0)
        # Fast path: warm persistent waypilot-agentd (<2 ms dispatch, warm KV cache, interrupts prior task)
        if send_daemon_request({"cmd": "ask", "goal": goal, "execute": execute, "from_voice": from_voice}, timeout_s=1.0, wait_reply=False) is not None:
            return
        cmd = [str(WAYPILOT_BIN), "ask", goal]
        if execute:
            cmd.insert(2, "--execute")
        log_file = Path.home() / ".cache" / "waypilot" / "last_agent_run.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        with open(log_file, "wb") as lf:
            subprocess.Popen(cmd, env=os.environ.copy(), stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)

    def _start_ptt(self) -> None:
        if self._ptt_active:
            return
        self._ptt_active = True
        send_daemon_request({"cmd": "stop_tts"}, timeout_s=0.2, wait_reply=False)
        self.recorder.start()
        publish_toast("LISTENING... (hold V, release to send to Qwen4)", level="info", duration_s=30.0)
        print("[hotkeys] PTT recording started...", flush=True)

    def _stop_ptt_and_transcribe(self) -> None:
        if not self._ptt_active:
            return
        self._ptt_active = False
        wav_path, dur_s = self.recorder.stop()
        if wav_path is None or dur_s < 0.25:
            publish_toast("PTT cancelled (too short)", level="info", duration_s=2.0)
            return

        def _worker(path: Path, dur: float):
            try:
                publish_toast(f"Transcribing {dur:.1f}s audio...", level="info", duration_s=3.0)
                text, ms = self.asr.transcribe_wav(path)
                print(f"[hotkeys] PTT transcribed in {ms} ms: {text!r}", flush=True)
                if not text:
                    publish_toast("No speech detected", level="info", duration_s=2.5)
                    return
                self._dispatch_qwen4(text, source_label=f"Voice ({ms:.0f}ms)", from_voice=True)
            except Exception as ex:
                print(f"[hotkeys] PTT error: {ex}", flush=True)
                publish_toast(f"Voice error: {ex}", level="danger", duration_s=4.0)
            finally:
                path.unlink(missing_ok=True)

        threading.Thread(target=_worker, args=(wav_path, dur_s), daemon=True).start()

    def _handle_bookmark(self) -> None:
        with self.ring_lock:
            bundle = self.ring.dump_repro_bundle(REPRO_ROOT, reason="hotkey_bookmark_45s")
        msg = f"Bookmarked 45s -> {bundle.name}"
        print(f"[hotkeys] {msg}", flush=True)
        publish_toast(msg, level="ok", duration_s=4.0)
        notify("Waypilot Repro Bookmarked", str(bundle))

    def _handle_toggle_dev(self) -> None:
        def _worker():
            res = send_daemon_request({"cmd": "dev_toggle", "scan": True, "duration_s": 25.0}, timeout_s=8.0, wait_reply=True)
            if res is None:
                set_dev_overlay(not is_dev_overlay_enabled())
            elif res.get("dev_mode") and res.get("scan"):
                sc = res["scan"]
                publish_toast(
                    f"DEV BOXES ON: {sc.get('npu_boxes', 0)} NPU (cyan) + {sc.get('ocr_boxes', 0)} OCR (green) in {sc.get('elapsed_ms', 0):.0f} ms",
                    level="ok",
                    duration_s=4.0,
                )

        threading.Thread(target=_worker, daemon=True).start()

    def _handle_toggle_npu(self) -> None:
        def _worker():
            if not self._npu_toggle_lock.acquire(blocking=False):
                return
            try:
                cur = self._detect_npu_badge()
                if cur.startswith("Opt-B"):
                    publish_toast("Switching XDNA2 NPU -> Option A (FastFlowLM)...", level="info", duration_s=4.0)
                    subprocess.run([str(NPU_MODE_SCRIPT), "option-a", "minicpm-v-4.7:1b"], check=False)
                    publish_npu_badge("Opt-A: minicpm-v-4.7:1b")
                    publish_toast("XDNA2 NPU active: Option A (FastFlowLM)", level="ok", duration_s=3.5)
                else:
                    cfg_now = load_config()
                    publish_toast(f"Switching XDNA2 NPU -> Option B ({cfg_now.npu.option_b_model})...", level="info", duration_s=4.0)
                    subprocess.run([str(NPU_MODE_SCRIPT), "option-b", cfg_now.npu.option_b_model], check=False)
                    publish_npu_badge(f"Opt-B: {cfg_now.npu.option_b_model}")
                    publish_toast(f"XDNA2 NPU active: Option B ({cfg_now.npu.option_b_model})", level="ok", duration_s=3.5)
            finally:
                self._npu_toggle_lock.release()

        threading.Thread(target=_worker, daemon=True).start()

    def _open_keyboards(self) -> list[evdev.InputDevice]:
        kbds: list[evdev.InputDevice] = []
        for path in evdev.list_devices():
            try:
                dev = evdev.InputDevice(path)
                if "waypilot" in (dev.name or "").lower():
                    dev.close()
                    continue
                caps = dev.capabilities()
                keys = caps.get(e.EV_KEY, [])
                if e.KEY_ESC in keys and e.KEY_LEFTCTRL in keys:
                    kbds.append(dev)
                else:
                    dev.close()
            except Exception:
                continue
        return kbds

    def run(self) -> None:
        signal.signal(signal.SIGINT, lambda *_: self.stop_event.set())
        signal.signal(signal.SIGTERM, lambda *_: self.stop_event.set())

        set_emergency_stop(False, reason="daemon_start")
        publish_npu_badge(self._detect_npu_badge())

        # Pre-warm local CPU Whisper model in background so first PTT press is instant (~160 ms)
        def _warm_asr():
            t0 = time.perf_counter()
            self.asr.load()
            print(f"[hotkeys] faster-whisper ({self.asr.model_name}) warm in {(time.perf_counter()-t0)*1000:.0f} ms", flush=True)

        threading.Thread(target=_warm_asr, daemon=True).start()
        threading.Thread(target=self._background_ring_worker, daemon=True).start()

        kbds = self._open_keyboards()
        sel = selectors.DefaultSelector()
        for dev in kbds:
            sel.register(dev, selectors.EVENT_READ)
        print(f"[hotkeys] Watching {len(kbds)} keyboard(s): {[d.name for d in kbds]}", flush=True)
        print("[hotkeys] Toshy ⌃⌥ (physical Left Ctrl + Left Win): ⌃⌥Space=Type | Hold ⌃⌥V=Voice | ⌃⌥D=Dev Boxes | ⌃⌥Esc=E-STOP | ⌃⌥R=Resume | ⌃⌥B=Repro 45s | ⌃⌥N=Toggle NPU", flush=True)

        try:
            while not self.stop_event.is_set():
                for key, _mask in sel.select(timeout=0.25):
                    dev: evdev.InputDevice = key.fileobj  # type: ignore[assignment]
                    try:
                        for ev in dev.read():
                            if ev.type != e.EV_KEY:
                                continue
                            if ev.value == 1:  # key down
                                self.pressed.add(ev.code)
                                name = e.KEY.get(ev.code, str(ev.code))
                                self.recent_keys.append({"ts": round(time.time(), 3), "k": name})
                                mac_ctrl = bool(self.pressed & MAC_CTRL_CODES)
                                mac_opt = bool(self.pressed & MAC_OPT_CODES)
                                mac_cmd = bool(self.pressed & MAC_CMD_CODES)
                                if mac_ctrl and mac_opt and not mac_cmd:
                                    if ev.code == e.KEY_ESC and self._debounced("estop"):
                                        print("[hotkeys] EMERGENCY STOP TRIGGERED!", flush=True)
                                        set_emergency_stop(True, reason="⌃⌥Esc")
                                        send_daemon_request({"cmd": "cancel"}, timeout_s=0.3, wait_reply=False)
                                        notify("Waypilot EMERGENCY STOP", "All agent input blocked. Press ⌃⌥R (Ctrl+Win+R) to resume.", "critical")
                                    elif ev.code == e.KEY_R and self._debounced("resume"):
                                        print("[hotkeys] Operator RESUMED.", flush=True)
                                        set_emergency_stop(False, reason="⌃⌥R")
                                        notify("Waypilot Resumed", "Agent input re-enabled (ARMED).")
                                    elif ev.code == e.KEY_SPACE and self._debounced("cmdbar", 0.5):
                                        self._launch_command_bar()
                                    elif ev.code == e.KEY_V and not self._ptt_active:
                                        self._start_ptt()
                                    elif ev.code == e.KEY_B and self._debounced("bookmark", 1.5):
                                        threading.Thread(target=self._handle_bookmark, daemon=True).start()
                                    elif ev.code == e.KEY_N and self._debounced("npu_toggle", 2.0):
                                        self._handle_toggle_npu()
                                    elif ev.code == e.KEY_D and self._debounced("dev_toggle", 0.6):
                                        self._handle_toggle_dev()
                            elif ev.value == 0:  # key up
                                self.pressed.discard(ev.code)
                                if ev.code == e.KEY_V and self._ptt_active:
                                    self._stop_ptt_and_transcribe()
                    except OSError:
                        continue
        finally:
            if self._ptt_active:
                self.recorder.stop()
            sel.close()
            for dev in kbds:
                dev.close()


if __name__ == "__main__":
    SkydiveHotkeyDaemon().run()
