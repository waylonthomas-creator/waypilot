#!/usr/bin/env python3
"""Global Wayland Hotkey + Push-to-Talk Voice + Type-to-Control + 45s Ring Daemon.

Toshy (macOS shortcuts via xwaykeyz) aware!
On a PC laptop with Toshy, pressing macOS Control (⌃ = physical Left Ctrl) +
Option (⌥ = physical Left Win) emits:
  - GUI apps:  KEY_LEFTMETA + KEY_LEFTALT
  - Terminals: KEY_LEFTCTRL + KEY_LEFTALT
This daemon matches both cleanly (and excludes KEY_RIGHTCTRL = Cmd) so there are
no conflicts with Toshy (Cmd+Space, Ctrl+Space, Cmd+Opt+R).

This daemon only listens, so KDE sees every key too. A hotkey must therefore be free
in KDE as Meta+Alt+<key>. R is not: Spectacle starts a screen recording with it.

Hotkeys (macOS ⌃⌥ = physical Left Ctrl + Left Win):
  ⌃⌥Space      -> TYPE-TO-CONTROL floating Spotlight command bar
  Hold ⌃⌥V     -> PUSH-TO-TALK voice control (~160 ms local Zen 5 Whisper -> Qwen4)
  ⌃⌥Esc        -> INSTANT EMERGENCY STOP (blocks all agent uinput in <1 ms)
  ⌃⌥U          -> RESUME operator (clears emergency stop)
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
        self.recorder = PushToTalkRecorder(_CFG.voice.mic_target)
        self.asr = LocalVoiceASR(
            model_name=_CFG.voice.whisper_model,
            cpu_threads=_CFG.voice.cpu_threads,
            vocabulary=_CFG.voice.vocabulary,
        )
        self._ptt_active = False
        self._known_devices: set[str] = set()

    def _debounced(self, name: str, cooldown_s: float = 0.6) -> bool:
        now = time.monotonic()
        if now - self._last_trigger.get(name, float("-inf")) < cooldown_s:
            return False
        self._last_trigger[name] = now
        return True

    def _background_ring_worker(self) -> None:
        cap = ScreenCapturer(max_shm_age_s=2.0)
        prev_img = None
        last_stamp: float | None = None
        last_badge_check = 0.0
        interval = 1.0 / max(0.5, self.ring_fps)

        while not self.stop_event.is_set():
            t0 = time.monotonic()
            stamp = cap.frame_stamp()
            # A still screen adds nothing to the history, so do not load and compress it again.
            unchanged = stamp is not None and stamp == last_stamp and not self.recent_keys
            pw = None if unchanged else cap._try_pipewire_shm()
            if pw is not None:
                last_stamp = stamp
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
            publish_toast("Blocked: E-STOP active (⌃⌥U to resume)", level="danger", duration_s=3.5)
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
        recorder = self.recorder
        t0 = time.monotonic()
        recorder.start()  # first, because opening the microphone takes a moment
        send_daemon_request({"cmd": "stop_tts"}, timeout_s=0.2, wait_reply=False)
        publish_toast("Opening microphone...", level="info", duration_s=3.0)

        def _announce() -> None:
            ready = recorder.wait_for_audio()
            print(f"[hotkeys] PTT microphone ready={ready} after {(time.monotonic() - t0) * 1000:.0f} ms", flush=True)
            if not self._ptt_active or self.recorder is not recorder:
                return
            if ready:
                publish_toast("LISTENING: speak now (release V to send)", level="ok", duration_s=30.0)
            else:
                publish_toast("The microphone is not sending any sound", level="danger", duration_s=4.0)

        threading.Thread(target=_announce, daemon=True).start()

    def _stop_ptt_and_transcribe(self) -> None:
        if not self._ptt_active:
            return
        self._ptt_active = False
        # Hand this recording to the worker, so that a new press starts a fresh one.
        recorder, self.recorder = self.recorder, PushToTalkRecorder(_CFG.voice.mic_target)

        def _worker() -> None:
            path: Path | None = None
            try:
                time.sleep(0.25)  # people let go of the key while finishing the last word
                path, dur = recorder.stop()
                if path is None or dur < 0.5:
                    publish_toast("Too short: hold V while you speak", level="info", duration_s=2.5)
                    return
                note = "" if self.asr.is_loaded else " (loading the speech model first)"
                publish_toast(f"Transcribing {dur:.1f}s audio{note}...", level="info", duration_s=30.0 if note else 5.0)
                heard = self.asr.transcribe_wav(path)
                print(f"[hotkeys] PTT heard {heard.text!r} ({heard.describe()}) {heard.problem}", flush=True)
                if heard.problem:
                    publish_toast(heard.problem, level="danger", duration_s=10.0)
                    send_daemon_request({"cmd": "say", "text": heard.spoken_problem}, timeout_s=0.5, wait_reply=False)
                    return
                if heard.too_loud and self._debounced("mic_too_loud", 600.0):
                    notify("Waypilot: microphone too loud", "Your voice is being distorted. Lower the microphone's input volume in System Settings > Sound.")
                self._dispatch_qwen4(heard.text, source_label="Heard", from_voice=True)
            except Exception as ex:
                print(f"[hotkeys] PTT error: {ex}", flush=True)
                publish_toast(f"Voice error: {ex}", level="danger", duration_s=4.0)
            finally:
                if path is not None:
                    path.unlink(missing_ok=True)

        threading.Thread(target=_worker, daemon=True).start()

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

    def _open_keyboards(self, paths: list[str]) -> list[evdev.InputDevice]:
        kbds: list[evdev.InputDevice] = []
        for path in paths:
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

    def _rescan_keyboards(self, sel: selectors.BaseSelector) -> None:
        """Watch keyboards that appeared since the last scan (plugged in, or recreated by Toshy)."""
        present = set(evdev.list_devices())
        self._known_devices &= present
        new = sorted(present - self._known_devices)
        self._known_devices |= present
        for dev in self._open_keyboards(new):
            sel.register(dev, selectors.EVENT_READ)
            print(f"[hotkeys] Watching keyboard: {dev.name}", flush=True)

    def _drop_keyboard(self, sel: selectors.BaseSelector, dev: evdev.InputDevice) -> None:
        print(f"[hotkeys] Keyboard gone: {dev.name}", flush=True)
        sel.unregister(dev)
        self._known_devices.discard(dev.path)
        self.pressed.clear()  # its key releases will never arrive
        dev.close()
        if self._ptt_active:
            self._stop_ptt_and_transcribe()

    def run(self) -> None:
        signal.signal(signal.SIGINT, lambda *_: self.stop_event.set())
        signal.signal(signal.SIGTERM, lambda *_: self.stop_event.set())

        # An Emergency Stop stays on across a restart; only the user clears it.
        if is_emergency_stopped():
            print("[hotkeys] Emergency Stop is still on from before.", flush=True)
            publish_toast("Emergency Stop is still on. Press ⌃⌥U (Ctrl+Win+U) to resume", level="danger", duration_s=8.0)
        publish_npu_badge(self._detect_npu_badge())

        # Pre-warm local CPU Whisper model in background so first PTT press is instant (~160 ms)
        def _warm_asr():
            t0 = time.perf_counter()
            self.asr.load()
            print(f"[hotkeys] faster-whisper ({self.asr.model_name}) warm in {(time.perf_counter()-t0)*1000:.0f} ms", flush=True)

        threading.Thread(target=_warm_asr, daemon=True).start()
        threading.Thread(target=self._background_ring_worker, daemon=True).start()

        sel = selectors.DefaultSelector()
        self._rescan_keyboards(sel)
        next_scan = time.monotonic() + 2.0
        print("[hotkeys] Toshy ⌃⌥ (physical Left Ctrl + Left Win): ⌃⌥Space=Type | Hold ⌃⌥V=Voice | ⌃⌥D=Dev Boxes | ⌃⌥Esc=E-STOP | ⌃⌥U=Resume | ⌃⌥B=Repro 45s | ⌃⌥N=Toggle NPU", flush=True)

        try:
            while not self.stop_event.is_set():
                if time.monotonic() >= next_scan:
                    self._rescan_keyboards(sel)
                    next_scan = time.monotonic() + 2.0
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
                                    if ev.code in (e.KEY_ESC, e.KEY_U, e.KEY_SPACE, e.KEY_V, e.KEY_B, e.KEY_N, e.KEY_D):
                                        print(f"[hotkeys] pressed Ctrl+Win+{name} on {dev.name}", flush=True)
                                    if ev.code == e.KEY_ESC and self._debounced("estop"):
                                        print("[hotkeys] EMERGENCY STOP TRIGGERED!", flush=True)
                                        set_emergency_stop(True, reason="⌃⌥Esc")
                                        send_daemon_request({"cmd": "cancel"}, timeout_s=0.3, wait_reply=False)
                                        notify("Waypilot EMERGENCY STOP", "All agent input blocked. Press ⌃⌥U (Ctrl+Win+U) to resume.", "critical")
                                    elif ev.code == e.KEY_U and self._debounced("resume"):
                                        print("[hotkeys] Operator RESUMED.", flush=True)
                                        set_emergency_stop(False, reason="⌃⌥U")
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
                    except BlockingIOError:
                        continue
                    except OSError:
                        self._drop_keyboard(sel, dev)
        finally:
            if self._ptt_active:
                self.recorder.stop()
            for key in list(sel.get_map().values()):
                key.fileobj.close()
            sel.close()


if __name__ == "__main__":
    SkydiveHotkeyDaemon().run()
