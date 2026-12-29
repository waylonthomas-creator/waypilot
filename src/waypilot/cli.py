#!/usr/bin/env python3
"""Unified Waypilot CLI (`waypilot`).

Subcommands:
  waypilot start [--mode option-b|option-a] [--model <name>]
  waypilot stop
  waypilot status
  waypilot mode {status|option-a|option-b|loom|off} [model]
  waypilot ask "<goal>" [--execute | --dry-run] [--max-turns N]
  waypilot mcp
  waypilot config [--init | --path]
  waypilot doctor
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from waypilot import __version__
from waypilot.config import CONFIG_PATH, ensure_default_config, live_execution_allowed, load_config


def _scripts_dir() -> Path:
    cfg = load_config()
    return cfg.paths.project_root / "scripts"


def _run_script(name: str, *args: str) -> int:
    script = _scripts_dir() / name
    if not script.is_file():
        print(f"ERROR: script not found: {script}", file=sys.stderr)
        return 1
    return subprocess.run([str(script), *args]).returncode


def _resolve_execute(requested: bool) -> bool:
    """Apply the live_execute master switch to --execute, telling the user when it wins."""
    if requested and not live_execution_allowed():
        print(f"NOTE: --execute ignored; live_execute is false ({CONFIG_PATH} or environment). Dry-run only.", file=sys.stderr)
        return False
    return bool(requested)


def cmd_start(args: argparse.Namespace) -> int:
    cfg = load_config()
    mode = args.mode or cfg.npu.default_mode
    if mode == "option-a":
        model = args.model or cfg.npu.option_a_model
        rc = _run_script("npu_mode.sh", "option-a", model)
        if rc != 0:
            return rc
        _run_script("start_pipewire_capture.sh")
        return _run_script("start_skydive_hud.sh")
    model = args.model or cfg.npu.option_b_model
    return _run_script("start_all.sh", model)


def cmd_stop(_args: argparse.Namespace) -> int:
    return _run_script("stop_all.sh")


def cmd_mode(args: argparse.Namespace) -> int:
    model = args.model
    if not model and args.target == "option-b":
        model = load_config().npu.option_b_model
    extra = [model] if model else []
    return _run_script("npu_mode.sh", args.target, *extra)


def cmd_trace(args: argparse.Namespace) -> int:
    from waypilot import trace

    if args.what in ("on", "off"):
        trace.switch(args.what == "on")
    elif args.what == "clear":
        trace.clear()
    print(f"Tracing is {'ON: everything you say and Waypilot does is written down' if trace.is_on() else 'off'} ({trace.FILE})")
    if not trace.is_on() and trace.FILE.exists():
        print("An earlier trace is still there. Delete it with: waypilot trace clear")
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    cfg = load_config()
    from waypilot import trace
    from waypilot.desktop_game_mcp import npu_status

    print(f"Waypilot v{__version__} | config={CONFIG_PATH}")
    print(f"LLM: {cfg.llm.model} ({cfg.llm.api_url})")
    if trace.is_on():
        print("Tracing: ON (turn it off with: waypilot trace off)")
    print(f"Voice TTS: {cfg.voice.tts_voice} (on_voice={cfg.voice.tts_on_voice}, always={cfg.voice.tts_always})")
    print()
    _run_script("npu_mode.sh", "status")
    print()
    print("=== Wayland Services ===")
    for unit in (
        "waypilot-agentd.service",
        "waypilot-pipewire.service",
        "waypilot-hotkeys.service",
        "waypilot-overlay.service",
        "lemond.service",
    ):
        r = subprocess.run(["systemctl", "--user", "is-active", unit], capture_output=True, text=True)
        print(f"  {unit:28s} {r.stdout.strip() or 'inactive'}")
    from waypilot.agent_daemon import send_daemon_request

    ping = send_daemon_request({"cmd": "ping"}, timeout_s=1.0)
    if ping:
        print(f"  agentd socket:               READY (turns_in_memory={ping.get('turns_in_memory')}, npu={ping.get('npu_connected')})")
    print()
    print("=== Runtime Probe ===")
    print(npu_status())
    return 0


def cmd_ask(args: argparse.Namespace) -> int:
    from waypilot.agent_daemon import send_daemon_request
    from waypilot.waiting import LIMIT_S

    if args.goal == "-":
        args.goal = sys.stdin.buffer.read().decode("utf-8")
        if not args.goal.strip():
            return 1
    args.execute = _resolve_execute(args.execute)
    if not args.no_daemon and not args.model:
        res = send_daemon_request(
            {"cmd": "ask", "goal": args.goal, "execute": bool(args.execute), "max_turns": args.max_turns},
            timeout_s=180.0 + LIMIT_S,  # without an answer the request would run a second time
            wait_reply=True,
        )
        if res is not None:
            if res.get("log"):
                print(res["log"])
            elif res.get("final"):
                print(res["final"])
            return 0 if res.get("ok") else 1

    from waypilot import qwen4_agent

    cfg = load_config()
    argv = [args.goal]
    if args.execute:
        argv.insert(0, "--execute")
    if args.max_turns:
        argv = ["--max-turns", str(args.max_turns), *argv]
    if args.model:
        argv = ["--model", args.model, *argv]
    else:
        argv = ["--model", cfg.llm.model, *argv]
    argv = ["--api", cfg.llm.api_url, *argv]
    old_argv = sys.argv
    try:
        sys.argv = ["waypilot ask", *argv]
        qwen4_agent.main()
    finally:
        sys.argv = old_argv
    return 0


def cmd_reset(_args: argparse.Namespace) -> int:
    from waypilot.agent_daemon import send_daemon_request

    res = send_daemon_request({"cmd": "reset"}, timeout_s=3.0)
    if res and res.get("ok"):
        print("Cleared Waypilot warm conversation memory.")
        return 0
    print("waypilot-agentd is not running.")
    return 1


def cmd_agentd(_args: argparse.Namespace) -> int:
    from waypilot.agent_daemon import serve_forever

    serve_forever()
    return 0


def cmd_mcp(_args: argparse.Namespace) -> int:
    from waypilot.desktop_game_mcp import mcp

    mcp.run()
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    if args.init:
        p = ensure_default_config(overwrite=args.force)
        print(f"Wrote config: {p}")
        return 0
    if args.path:
        print(CONFIG_PATH)
        return 0
    if not CONFIG_PATH.is_file():
        ensure_default_config(overwrite=False)
    print(CONFIG_PATH.read_text(encoding="utf-8"))
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    return _run_script("check_npu.sh")


def cmd_chrome(args: argparse.Namespace) -> int:
    from waypilot.browser_cdp import launch_chrome_with_cdp

    res = launch_chrome_with_cdp(port=args.port, profile_dir=args.profile, url=args.url)
    print(json.dumps(res, indent=2))
    return 0 if res.get("ok") else 1


def cmd_workflow(args: argparse.Namespace) -> int:
    from waypilot.agent_daemon import send_daemon_request
    from waypilot.workflows import delete_workflow, list_workflows, run_workflow

    action = args.wf_action
    if action == "list":
        wfs = list_workflows()
        if not wfs:
            print("No saved workflows yet.")
            return 0
        for wf in wfs:
            print(f"  {wf['slug']:22s} ({wf['step_count']} steps)  {wf.get('description', '')}")
        return 0
    if action == "delete":
        res = delete_workflow(args.name)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if action == "run":
        args.execute = _resolve_execute(args.execute)
        res = send_daemon_request(
            {"cmd": "run_workflow", "name": args.name, "execute": bool(args.execute)},
            timeout_s=60.0,
            wait_reply=True,
        )
        if res is None:
            from waypilot.reflex_engine import ThreeSpeedOperator

            cfg = load_config()
            op = ThreeSpeedOperator(zmq_endpoint=None, dry_run=not args.execute, repro_root=cfg.paths.repro_dir)
            res = run_workflow(args.name, op, dry_run=not args.execute, cdp_url=cfg.browser.cdp_url)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    return 1


def cmd_memory(args: argparse.Namespace) -> int:
    from waypilot.memory_store import forget_fact, load_memory, remember_fact

    if args.mem_action == "list":
        mem = load_memory()
        if not mem:
            print("(no saved facts)")
            return 0
        for k, v in sorted(mem.items()):
            print(f"  {k} = {v}")
        return 0
    if args.mem_action == "set":
        res = remember_fact(args.key, args.value)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    if args.mem_action == "forget":
        res = forget_fact(args.key)
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1
    return 1


def cmd_race(_args: argparse.Namespace) -> int:
    from waypilot.race import main as race

    return race()


def cmd_say(args: argparse.Namespace) -> int:
    import subprocess as sp
    from waypilot.control_bus import speech_playback
    from waypilot.voice_tts import SHM_WAV, LocalVoiceTTS

    cfg = load_config()
    tts = LocalVoiceTTS(voice_name=args.voice or cfg.voice.tts_voice)
    ok, ms = tts.synthesize_to_wav(args.text, SHM_WAV)
    if not ok:
        print("ERROR: Piper TTS synthesis failed.", file=sys.stderr)
        return 1
    print(f"Synthesized in {ms:.1f} ms -> {SHM_WAV}")
    if not args.no_play:
        cmd = tts._player_cmd(SHM_WAV)
        if cmd:
            with speech_playback():
                sp.run(cmd, check=False)
    return 0


def cmd_dev(args: argparse.Namespace) -> int:
    import time
    from waypilot.agent_daemon import send_daemon_request
    from waypilot.control_bus import is_dev_overlay_enabled, set_dev_overlay

    action = args.dev_action
    if action in ("on", "off", "toggle"):
        wanted = True if action == "on" else (False if action == "off" else None)
        res = send_daemon_request(
            {"cmd": "dev_toggle", "enabled": wanted, "scan": (wanted is not False), "duration_s": 25.0},
            timeout_s=10.0,
            wait_reply=True,
        )
        if res is None:
            new_state = (not is_dev_overlay_enabled()) if wanted is None else wanted
            set_dev_overlay(new_state)
            res = {"ok": True, "dev_mode": new_state}
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if action == "scan":
        res = send_daemon_request(
            {"cmd": "dev_scan", "region": args.region, "duration_s": args.duration, "include_ocr": not args.no_ocr},
            timeout_s=15.0,
            wait_reply=True,
        )
        if res is None:
            print("ERROR: waypilot-agentd is not running (run 'waypilot start').", file=sys.stderr)
            return 1
        print(json.dumps(res, indent=2))
        return 0 if res.get("ok") else 1

    if action == "watch":
        set_dev_overlay(True, clear_boxes=False)
        print(f"Live Developer Overlay active (region={args.region}, every {args.interval:.1f}s). Press Ctrl+C to stop.")
        try:
            while True:
                res = send_daemon_request(
                    {"cmd": "dev_scan", "region": args.region, "duration_s": max(3.0, args.interval + 2.0), "include_ocr": not args.no_ocr},
                    timeout_s=15.0,
                    wait_reply=True,
                )
                if res and res.get("ok"):
                    print(
                        f"  [dev watch] {res['npu_boxes']} NPU (cyan) + {res['ocr_boxes']} OCR (green) "
                        f"in {res['elapsed_ms']} ms",
                        flush=True,
                    )
                else:
                    print("  [dev watch] agentd offline or busy", flush=True)
                time.sleep(max(0.4, args.interval))
        except KeyboardInterrupt:
            set_dev_overlay(False, clear_boxes=True)
            print("\nDeveloper Overlay stopped.")
        return 0

    return 1


def main() -> None:
    ap = argparse.ArgumentParser(prog="waypilot", description=f"Waypilot v{__version__} — Local Wayland AI Co-Pilot")
    ap.add_argument("--version", action="version", version=f"waypilot {__version__}")
    sub = ap.add_subparsers(dest="command", required=True)

    p_start = sub.add_parser("start", help="Start NPU vision, PipeWire capture, HUD overlay & hotkeys")
    p_start.add_argument("--mode", choices=["option-b", "option-a"], default=None)
    p_start.add_argument("--model", default=None)
    p_start.set_defaults(func=cmd_start)

    p_stop = sub.add_parser("stop", help="Stop all Waypilot services and NPU runtimes")
    p_stop.set_defaults(func=cmd_stop)

    p_status = sub.add_parser("status", help="Show NPU, Wayland services, and Loom status")
    p_status.set_defaults(func=cmd_status)

    p_trace = sub.add_parser("trace", help="Write down what is heard and done, for testing (off by default)")
    p_trace.add_argument("what", nargs="?", choices=["on", "off", "clear", "status"], default="status")
    p_trace.set_defaults(func=cmd_trace)

    p_mode = sub.add_parser("mode", help="Switch exclusive /dev/accel/accel0 NPU mode")
    p_mode.add_argument("target", choices=["status", "option-a", "option-b", "loom", "off"])
    p_mode.add_argument("model", nargs="?", default=None)
    p_mode.set_defaults(func=cmd_mode)

    p_ask = sub.add_parser("ask", help="Send a command to Waypilot (uses warm agentd daemon if running)")
    p_ask.add_argument("goal", help="Instruction or - to read UTF-8 text from stdin")
    p_ask.add_argument("--execute", action="store_true", help="Enable live /dev/uinput clicks/keys (default: dry-run)")
    p_ask.add_argument("--max-turns", type=int, default=None)
    p_ask.add_argument("--model", default=None)
    p_ask.add_argument("--no-daemon", action="store_true", help="Bypass waypilot-agentd and run one-shot")
    p_ask.set_defaults(func=cmd_ask)

    p_reset = sub.add_parser("reset", help="Clear warm multi-turn conversation memory in waypilot-agentd")
    p_reset.set_defaults(func=cmd_reset)

    p_agentd = sub.add_parser("agentd", help="Run the persistent warm agent daemon in the foreground")
    p_agentd.set_defaults(func=cmd_agentd)

    p_mcp = sub.add_parser("mcp", help="Run the Waypilot MCP 2.x stdio server")
    p_mcp.set_defaults(func=cmd_mcp)

    p_cfg = sub.add_parser("config", help="Show or initialize ~/.config/waypilot/config.toml")
    p_cfg.add_argument("--init", action="store_true", help="Create default config file")
    p_cfg.add_argument("--force", action="store_true", help="Overwrite existing config when used with --init")
    p_cfg.add_argument("--path", action="store_true", help="Print config file path only")
    p_cfg.set_defaults(func=cmd_config)

    p_doc = sub.add_parser("doctor", help="Run full NPU / XRT / Loom hardware health check")
    p_doc.set_defaults(func=cmd_doctor)

    p_chr = sub.add_parser("chrome", help="Launch Chrome with CDP remote debugging (127.0.0.1:9222) and persistent profile")
    p_chr.add_argument("url", nargs="?", default=None)
    p_chr.add_argument("--port", type=int, default=9222)
    p_chr.add_argument("--profile", default=None, help="Custom Chrome user-data-dir (default: ~/.local/share/waypilot/chrome-profile)")
    p_chr.set_defaults(func=cmd_chrome)

    p_wf = sub.add_parser("workflow", help="Manage and run saved reflex workflows/macros")
    wf_sub = p_wf.add_subparsers(dest="wf_action", required=True)
    wf_sub.add_parser("list", help="List saved workflows")
    p_wf_run = wf_sub.add_parser("run", help="Run a saved workflow by name")
    p_wf_run.add_argument("name")
    p_wf_run.add_argument("--execute", action="store_true", help="Execute live actions (default: dry-run)")
    p_wf_del = wf_sub.add_parser("delete", help="Delete a saved workflow")
    p_wf_del.add_argument("name")
    p_wf.set_defaults(func=cmd_workflow)

    p_mem = sub.add_parser("memory", help="Inspect or edit persistent personal memory (~/.config/waypilot/memory.json)")
    mem_sub = p_mem.add_subparsers(dest="mem_action", required=True)
    mem_sub.add_parser("list", help="List remembered facts")
    p_mem_set = mem_sub.add_parser("set", help="Remember a key/value fact")
    p_mem_set.add_argument("key")
    p_mem_set.add_argument("value")
    p_mem_del = mem_sub.add_parser("forget", help="Forget a key")
    p_mem_del.add_argument("key")
    p_mem.set_defaults(func=cmd_memory)

    p_race = sub.add_parser("race", help="Time the same everyday tasks by hand and by voice")
    p_race.set_defaults(func=cmd_race)

    p_say = sub.add_parser("say", help="Test local CPU Piper TTS spoken voice reply")
    p_say.add_argument("text")
    p_say.add_argument("--voice", default=None)
    p_say.add_argument("--no-play", action="store_true", help="Synthesize WAV only without playing audio")
    p_say.set_defaults(func=cmd_say)

    p_dev = sub.add_parser("dev", help="Developer / Test Mode: draw live NPU + OCR clicking boxes on screen")
    dev_sub = p_dev.add_subparsers(dest="dev_action", required=True)
    dev_sub.add_parser("on", help="Enable Developer Overlay Mode and run an immediate scan")
    dev_sub.add_parser("off", help="Disable Developer Overlay Mode and clear boxes")
    dev_sub.add_parser("toggle", help="Toggle Developer Overlay Mode")
    p_dev_scan = dev_sub.add_parser("scan", help="Run a one-shot NPU + OCR scan and display boxes on screen")
    p_dev_scan.add_argument("--region", choices=["full", "top", "taskbar", "left_sidebar"], default="full")
    p_dev_scan.add_argument("--duration", type=float, default=15.0)
    p_dev_scan.add_argument("--no-ocr", action="store_true")
    p_dev_watch = dev_sub.add_parser("watch", help="Continuously refresh live clicking boxes on screen until Ctrl+C")
    p_dev_watch.add_argument("--region", choices=["full", "top", "taskbar", "left_sidebar"], default="full")
    p_dev_watch.add_argument("--interval", type=float, default=1.8)
    p_dev_watch.add_argument("--no-ocr", action="store_true")
    p_dev.set_defaults(func=cmd_dev)

    args = ap.parse_args()
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
