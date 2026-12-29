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

Copilot key (the main shortcut):
  Hold         -> PUSH-TO-TALK voice control
  Tap          -> TYPE-TO-CONTROL command bar

Hotkeys (macOS ⌃⌥ = physical Left Ctrl + Left Win):
  ⌃⌥Space      -> TYPE-TO-CONTROL floating Spotlight command bar
  Hold ⌃⌥V     -> PUSH-TO-TALK voice control (~160 ms local Zen 5 Whisper -> Qwen4)
  ⌃⌥Esc        -> INSTANT EMERGENCY STOP (blocks all agent uinput in <1 ms)
  ⌃⌥U          -> RESUME operator (clears emergency stop)
  ⌃⌥B          -> BOOKMARK last 45s of live PipeWire frames to repro_bundles/
  ⌃⌥N          -> TOGGLE NPU mode (Option B OmniParser <-> Option A FastFlowLM)
"""
from __future__ import annotations

import selectors
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

import evdev
from evdev import ecodes as e

from waypilot.agent_daemon import send_daemon_request
from waypilot.bar_view import LISTENING
from waypilot.capture import ScreenCapturer, compute_frame_delta
from waypilot.config import live_execution_allowed, load_config
from waypilot.continuous_voice import Listener, Segmenter, record_raw
from waypilot.control_bus import (
    cancel_countdown,
    clear_typing_request,
    is_dev_overlay_enabled,
    is_emergency_stopped,
    publish_npu_badge,
    publish_toast,
    request_typing,
    set_dev_overlay,
    set_emergency_stop,
)
from waypilot.ring_buffer import DebugRingBuffer
from waypilot import action_check, corrections, listen_ahead, sending, timeline, trace
from waypilot.typed_command import spawn_ask
from waypilot.voice_asr import LocalVoiceASR, PushToTalkRecorder

_CFG = load_config()
ROOT = _CFG.paths.project_root
REPRO_ROOT = _CFG.paths.repro_dir
NPU_MODE_SCRIPT = ROOT / "scripts" / "npu_mode.sh"
EXEC_PREF_FILE = Path.home() / ".cache" / "waypilot" / "exec_mode"

# Toshy macOS Control (⌃ = physical Left Ctrl -> KEY_LEFTMETA in GUI, KEY_LEFTCTRL in Terminals)
# + Option (⌥ = physical Left Win -> KEY_LEFTALT). Exclude KEY_RIGHTCTRL (macOS Cmd).
MAC_CTRL_CODES = {e.KEY_LEFTMETA, e.KEY_LEFTCTRL}
MAC_OPT_CODES = {e.KEY_LEFTALT}
MAC_CMD_CODES = {e.KEY_RIGHTCTRL}

# The Copilot key sends Meta+Shift+F23, and Toshy changes the modifiers, so only F23 is checked.
COPILOT_KEY = e.KEY_F23
TAP_MAX_S = 0.3  # a shorter press of the Copilot key is a tap
MAX_RECORDING_S = 60.0
TAIL_S = 0.25
TALK_KEY_NAMES = {COPILOT_KEY: "the Copilot key", e.KEY_V: "V"}


def notify(title: str, body: str, urgency: str = "normal") -> None:
    if shutil.which("notify-send"):
        try:
            subprocess.Popen(
                ["notify-send", "-a", "Waypilot", "-i", str(ROOT / "assets" / "waypilot-icon.png"), "-u", urgency, "-t", "3500", title, body],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass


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
        self.listener: Listener | None = None
        self._ptt_closing = threading.Event()
        self._cancel_listener: threading.Thread | None = None
        self._ptt_active = False
        self._ptt_cancelled = False  # pressing the key ended a countdown
        self._ptt_key = e.KEY_V  # the key being held, the keyboard it is on, and when it went down
        self._ptt_device: evdev.InputDevice | None = None
        self._ptt_pressed_at = 0.0  # event time
        self._ptt_started = 0.0  # monotonic time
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
            unchanged = stamp is not None and stamp == last_stamp
            pw = None if unchanged else cap._try_pipewire_shm()
            if pw is not None:
                last_stamp = stamp
                img, _ms = pw
                delta = compute_frame_delta(prev_img, img)
                prev_img = img
                with self.ring_lock:
                    self.ring.record(
                        image=img,
                        elements=[],
                        frame_delta=delta,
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
        """Open the type box in the overlay, and say so if the overlay is not there to do it."""
        request_typing()

        def _check() -> None:
            if clear_typing_request():
                print("[hotkeys] the overlay did not open the type box", flush=True)
                notify("Waypilot's bar is not running", "Run \"waypilot start\" to bring it back.", "critical")  # also shown in Do Not Disturb

        threading.Timer(1.5, _check).start()

    def _dispatch_qwen4(self, goal: str, source_label: str, from_voice: bool = False, utterance: str = "") -> None:
        if is_emergency_stopped():
            publish_toast("Waypilot is stopped. Press Left Ctrl + Left Win + U to resume.", level="danger", duration_s=3.5)
            return
        execute = _want_live_execute()
        publish_toast(f"{source_label}: {goal}", duration_s=30.0, dry_run=not execute)
        if from_voice:
            self._cancel_listener = None  # an older one must not take the countdown of this request
        # Fast path: warm persistent waypilot-agentd (<2 ms dispatch, warm KV cache, interrupts prior task)
        if send_daemon_request({"cmd": "ask", "goal": goal, "execute": execute, "from_voice": from_voice, "utterance": utterance}, timeout_s=1.0, wait_reply=False) is not None:
            # A correction or a yes can stand for an earlier "type ... and press enter", which only the assistant remembers.
            if from_voice and (sending.sends(goal) or corrections.is_correction(goal) or action_check.is_bare_yes(goal)):
                threading.Thread(target=self._listen_for_cancel, daemon=True).start()
            return
        spawn_ask(goal, execute)

    def _listen_for_cancel(self) -> None:
        """The assistant is about to show a countdown. Until it ends, a spoken "cancel" stops it without any key."""
        limit = time.monotonic() + _CFG.llm.max_seconds
        self._cancel_listener = mine = threading.current_thread()  # a newer request replaces an older one
        try:
            sending.listen_for_cancel(
                self.asr, lambda: record_raw(_CFG.voice.mic_target), Segmenter,
                lambda: self._cancel_listener is mine and time.monotonic() < limit and not self._ptt_active and not is_emergency_stopped(),
            )
        except Exception as ex:
            print(f"[hotkeys] cannot listen for a cancel: {type(ex).__name__}", flush=True)

    def _listening(self) -> bool:
        return self.listener is not None and self.listener.thread.is_alive()

    def _stop_listening(self) -> None:
        if self.listener is not None:
            self.listener.stop.set()

    def _toggle_listening(self) -> None:
        if self._listening():
            self._stop_listening()
        elif self._ptt_active or self._ptt_closing.is_set():
            publish_toast("Finish push-to-talk before starting voice preview.", duration_s=2.0)
        elif not is_emergency_stopped():
            self.listener = Listener(self.asr, _CFG.voice.mic_target)
            self.listener.thread.start()

    def _start_ptt(self, key: int = e.KEY_V, device: evdev.InputDevice | None = None, pressed_at: float = 0.0) -> None:
        if self._ptt_active or self._listening():
            return
        self._ptt_cancelled = cancel_countdown("talk")  # the user has something to say about it
        self._ptt_active = True
        self._ptt_key, self._ptt_device, self._ptt_pressed_at = key, device, pressed_at
        recorder = self.recorder
        t0 = self._ptt_started = time.monotonic()
        recording: Path | None = None
        try:
            recording = recorder.start()  # first, because opening the microphone takes a moment
        except OSError as ex:
            print(f"[hotkeys] cannot record: {ex}", flush=True)
        send_daemon_request({"cmd": "stop_tts"}, timeout_s=0.2, wait_reply=False)
        if key != COPILOT_KEY:
            publish_toast("Opening the microphone", duration_s=3.0)

        def _announce() -> None:
            if key == COPILOT_KEY:
                # It may still be a tap, which should not flash "Listening".
                time.sleep(max(0.0, t0 + TAP_MAX_S + 0.02 - time.monotonic()))
                if not self._ptt_active or self.recorder is not recorder:
                    return
            ready = recorder.wait_for_audio()
            print(f"[hotkeys] PTT microphone ready={ready} after {(time.monotonic() - t0) * 1000:.0f} ms", flush=True)
            if not self._ptt_active or self.recorder is not recorder:
                return
            if ready:
                publish_toast(
                    f"{'Cancelled. ' if self._ptt_cancelled else ''}Listening. Let go of {TALK_KEY_NAMES[key]} to send.", duration_s=MAX_RECORDING_S,
                    kind=LISTENING, dry_run=not _want_live_execute(), audio=str(recording or ""),
                )
                if recording is not None and not is_emergency_stopped():
                    self._listen_ahead(recorder, recording)
            else:
                publish_toast("The microphone is not sending any sound", level="danger", duration_s=4.0)

        threading.Thread(target=_announce, daemon=True).start()

    def _listen_ahead(self, recorder: PushToTalkRecorder, recording: Path) -> None:
        """While the user speaks: have the screen read, and open an app as soon as it is clearly named."""
        send_daemon_request({"cmd": "listen", "on": True}, timeout_s=0.3, wait_reply=False)
        if not _CFG.voice.act_while_talking or not self.asr.is_loaded:
            return
        utterance = recording.stem

        def _start(step: str) -> None:
            print("[hotkeys] starting an early app step", flush=True)
            send_daemon_request(
                {"cmd": "early", "step": step, "utterance": utterance, "execute": _want_live_execute()}, timeout_s=1.0, wait_reply=False
            )

        listen_ahead.follow(
            hear=lambda: self.asr.transcribe_wav(recording),
            going=lambda: self._ptt_active and self.recorder is recorder and not is_emergency_stopped(),
            start=_start,
        )

    def _take_recorder(self) -> PushToTalkRecorder:
        """End the current recording's turn, so that a new press starts a fresh one."""
        self._ptt_active = False
        self._ptt_closing.set()
        recorder, self.recorder = self.recorder, PushToTalkRecorder(_CFG.voice.mic_target)
        return recorder

    def _discard_ptt(self, why: str = "") -> None:
        """Stop recording without acting on what was said."""
        if not self._ptt_active:
            return
        recorder = self._take_recorder()

        def _worker() -> None:
            send_daemon_request({"cmd": "listen", "on": False}, timeout_s=0.3, wait_reply=False)
            try:
                path, _dur = recorder.stop()
            finally:
                self._ptt_closing.clear()
            if path is not None:
                path.unlink(missing_ok=True)

        threading.Thread(target=_worker, daemon=True).start()
        if why:
            print(f"[hotkeys] recording discarded: {why}", flush=True)
            publish_toast(f"{why} Nothing was sent.", level="danger", duration_s=5.0)

    def _release_talk_key(self, released_at: float) -> None:
        held_s = released_at - self._ptt_pressed_at
        is_tap = self._ptt_key == COPILOT_KEY and held_s < TAP_MAX_S
        print(f"[hotkeys] {TALK_KEY_NAMES[self._ptt_key]} held for {held_s:.2f} s: {'tap' if is_tap else 'talk'}", flush=True)
        if is_tap:
            self._discard_ptt()
            if self._debounced("cmdbar", 0.5):
                self._launch_command_bar()
        else:
            self._stop_ptt_and_transcribe()

    @staticmethod
    def _confirm_cancel(more: str = "") -> None:
        publish_toast(f"Cancelled. Nothing was typed.{more}", level="ok", duration_s=4.0)

    def _check_talk_key(self, idle: bool) -> None:
        """Never leave the microphone on because the release of the key got lost."""
        if not self._ptt_active:
            return
        if time.monotonic() - self._ptt_started > MAX_RECORDING_S:
            self._discard_ptt(f"Stopped listening after {MAX_RECORDING_S:.0f} seconds.")
        elif idle and self._ptt_device is not None:  # every event has been read
            try:
                held = self._ptt_key in self._ptt_device.active_keys()
            except OSError:
                held = False
            if not held:
                self._discard_ptt("The keyboard was interrupted.")

    def _stop_ptt_and_transcribe(self) -> None:
        if not self._ptt_active:
            return
        key_name, cancelled = TALK_KEY_NAMES[self._ptt_key], self._ptt_cancelled
        recorder = self._take_recorder()

        let_go = time.time()

        def _worker() -> None:
            path: Path | None = None
            try:
                time.sleep(TAIL_S)  # people let go of the key while finishing the last word
                try:
                    path, dur = recorder.stop()
                finally:
                    self._ptt_closing.clear()
                if cancelled and (path is None or dur < 0.5):
                    self._confirm_cancel()
                    return
                if path is None or dur < 0.5:
                    publish_toast(f"Too short: hold {key_name} while you speak", level="ok", duration_s=4.0)
                    return
                note = "" if self.asr.is_loaded else " (loading the speech model first)"
                publish_toast(f"Writing down what you said{note}", level="info", duration_s=30.0 if note else 5.0)
                heard = self.asr.transcribe_wav(path)
                print(f"[hotkeys] PTT {heard.describe()} accepted={not heard.problem}", flush=True)
                trace.write(f"[heard] {heard.text!r} {heard.describe()} {heard.problem}")
                utterance = path.stem
                timeline.note(utterance, "first_word", at=let_go + TAIL_S - heard.seconds + heard.speech_start)
                timeline.note(utterance, "let_go", at=let_go)
                timeline.note(utterance, "heard")
                if cancelled and ((again := sending.only_cancels(heard.text)) or heard.problem and len(heard.text.split()) <= 3):
                    # Pressing the key has cancelled it already, so there is nothing to repeat.
                    send_daemon_request({"cmd": "listen", "on": False}, timeout_s=0.3, wait_reply=False)
                    self._confirm_cancel("" if again else " I didn't catch the rest.")
                    return
                if heard.problem:
                    send_daemon_request({"cmd": "listen", "on": False}, timeout_s=0.3, wait_reply=False)
                    publish_toast(heard.problem, level="danger", duration_s=10.0)
                    send_daemon_request({"cmd": "say", "text": heard.spoken_problem}, timeout_s=0.5, wait_reply=False)
                    return
                if heard.too_loud and self._debounced("mic_too_loud", 600.0):
                    notify("Waypilot: microphone too loud", "Your voice is being distorted. Lower the microphone's input volume in System Settings > Sound.")
                self._dispatch_qwen4(heard.text, source_label="Heard", from_voice=True, utterance=utterance)
            except Exception as ex:
                print(f"[hotkeys] PTT error: {type(ex).__name__}", flush=True)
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
        self._stop_listening()
        if self._ptt_device is dev:
            self._discard_ptt("The keyboard was interrupted.")
        dev.close()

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
        print("[hotkeys] Copilot key: hold=Voice, tap=Type", flush=True)
        print("[hotkeys] Toshy ⌃⌥ (physical Left Ctrl + Left Win): ⌃⌥Space=Type | ⌃⌥V=Voice | ⌃⌥D=Dev Boxes | ⌃⌥Esc=E-STOP | ⌃⌥U=Resume | ⌃⌥B=Repro 45s | ⌃⌥N=Toggle NPU", flush=True)

        try:
            while not self.stop_event.is_set():
                if time.monotonic() >= next_scan:
                    self._rescan_keyboards(sel)
                    next_scan = time.monotonic() + 2.0
                events = sel.select(timeout=0.25)
                self._check_talk_key(idle=not events)
                for key, _mask in events:
                    dev: evdev.InputDevice = key.fileobj  # type: ignore[assignment]
                    try:
                        for ev in dev.read():
                            if ev.type != e.EV_KEY:
                                continue
                            if ev.value == 1:  # key down
                                was_down = ev.code in self.pressed
                                self.pressed.add(ev.code)
                                name = e.KEY.get(ev.code, str(ev.code))
                                mac_ctrl = bool(self.pressed & MAC_CTRL_CODES)
                                mac_opt = bool(self.pressed & MAC_OPT_CODES)
                                mac_cmd = bool(self.pressed & MAC_CMD_CODES)
                                if ev.code == e.KEY_ESC:
                                    cancel_countdown("key")
                                if ev.code == COPILOT_KEY and not was_down:
                                    if self._listening():
                                        self._stop_listening()
                                    else:
                                        self._start_ptt(COPILOT_KEY, dev, ev.timestamp())
                                elif mac_ctrl and mac_opt and not mac_cmd:
                                    if ev.code in (e.KEY_ESC, e.KEY_U, e.KEY_SPACE, e.KEY_V, e.KEY_B, e.KEY_N, e.KEY_D):
                                        print(f"[hotkeys] pressed Ctrl+Win+{name} on {dev.name}", flush=True)
                                    if ev.code == e.KEY_ESC and self._debounced("estop"):
                                        print("[hotkeys] EMERGENCY STOP TRIGGERED!", flush=True)
                                        self._stop_listening()
                                        set_emergency_stop(True, reason="⌃⌥Esc")
                                        send_daemon_request({"cmd": "cancel"}, timeout_s=0.3, wait_reply=False)
                                        notify("Waypilot EMERGENCY STOP", "All agent input blocked. Press ⌃⌥U (Ctrl+Win+U) to resume.", "critical")
                                    elif ev.code == e.KEY_U and self._debounced("resume"):
                                        print("[hotkeys] Operator RESUMED.", flush=True)
                                        set_emergency_stop(False, reason="⌃⌥U")
                                        notify("Waypilot Resumed", "Agent input re-enabled (ARMED).")
                                    elif ev.code == e.KEY_SPACE and self._debounced("cmdbar", 0.5):
                                        self._launch_command_bar()
                                    elif ev.code == e.KEY_V and not was_down:
                                        if _CFG.voice.shortcut_mode == "toggle":
                                            self._toggle_listening()
                                        else:
                                            self._start_ptt(e.KEY_V, dev, ev.timestamp())
                                    elif ev.code == e.KEY_B and self._debounced("bookmark", 1.5):
                                        threading.Thread(target=self._handle_bookmark, daemon=True).start()
                                    elif ev.code == e.KEY_N and self._debounced("npu_toggle", 2.0):
                                        self._handle_toggle_npu()
                                    elif ev.code == e.KEY_D and self._debounced("dev_toggle", 0.6):
                                        self._handle_toggle_dev()
                            elif ev.value == 0:  # key up
                                self.pressed.discard(ev.code)
                                if self._ptt_active and ev.code == self._ptt_key:
                                    self._release_talk_key(ev.timestamp())
                    except BlockingIOError:
                        continue
                    except OSError:
                        self._drop_keyboard(sel, dev)
        finally:
            self._stop_listening()
            if self.listener is not None:
                self.listener.thread.join(timeout=1.0)
            if self._ptt_active and (path := self.recorder.stop()[0]) is not None:
                path.unlink(missing_ok=True)
            for key in list(sel.get_map().values()):
                key.fileobj.close()
            sel.close()


if __name__ == "__main__":
    SkydiveHotkeyDaemon().run()
