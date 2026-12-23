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
from waypilot.config import CONFIG_PATH, ensure_default_config, load_config


def _scripts_dir() -> Path:
    cfg = load_config()
    return cfg.paths.project_root / "scripts"


def _run_script(name: str, *args: str) -> int:
    script = _scripts_dir() / name
    if not script.is_file():
        print(f"ERROR: script not found: {script}", file=sys.stderr)
        return 1
    return subprocess.run([str(script), *args]).returncode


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
    extra = [args.model] if args.model else []
    return _run_script("npu_mode.sh", args.target, *extra)


def cmd_status(_args: argparse.Namespace) -> int:
    cfg = load_config()
    from waypilot.desktop_game_mcp import npu_status

    print(f"Waypilot v{__version__} | config={CONFIG_PATH}")
    print(f"LLM: {cfg.llm.model} ({cfg.llm.api_url})")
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

    if not args.no_daemon and not args.model:
        res = send_daemon_request(
            {"cmd": "ask", "goal": args.goal, "execute": bool(args.execute), "max_turns": args.max_turns},
            timeout_s=180.0,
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

    p_mode = sub.add_parser("mode", help="Switch exclusive /dev/accel/accel0 NPU mode")
    p_mode.add_argument("target", choices=["status", "option-a", "option-b", "loom", "off"])
    p_mode.add_argument("model", nargs="?", default=None)
    p_mode.set_defaults(func=cmd_mode)

    p_ask = sub.add_parser("ask", help="Send a command to Waypilot (uses warm agentd daemon if running)")
    p_ask.add_argument("goal", help="Instruction (e.g. 'Open Chrome')")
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

    args = ap.parse_args()
    raise SystemExit(args.func(args))


if __name__ == "__main__":
    main()
