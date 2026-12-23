#!/usr/bin/env python3
"""Interactive bridge: XDNA 2 NPU Vision + Fast OCR -> Qwen4-35B-A3B on Loom/Lemonade.

Usage (dry-run by default; pass --execute to actually send uinput clicks/keys):
  PYTHONPATH=src .venv/bin/python src/qwen4_operator_demo.py "Click the Review button"
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

import httpx

from reflex_engine import ThreeSpeedOperator

SYSTEM_PROMPT = """You are a fast local desktop & game control operator.
Given numbered screen elements `[id] kind "label" center=(x,y) ...` and a user goal,
reply ONLY with a single compact JSON object (no markdown, no explanation):
  {"action": "click_element", "id": <int>}
  {"action": "hold_key", "key": "<key>", "hold_ms": <int>}
  {"action": "type_text", "text": "<str>"}
  {"action": "done", "reason": "<short>"}
"""


def main() -> None:
    ap = argparse.ArgumentParser(description="Qwen4 Loom + XDNA 2 NPU Operator Demo")
    ap.add_argument("goal", help="Instruction for Qwen4 (e.g. 'Click the Review button')")
    ap.add_argument("--api", default=os.environ.get("LOOM_API", "http://127.0.0.1:13305/api/v1/chat/completions"))
    ap.add_argument("--model", default=os.environ.get("LOOM_MODEL", "Qwen4-35B-A3B-Uncensored-UD-Q4_K_XL-Loom"))
    ap.add_argument("--execute", action="store_true", help="Actually inject uinput action (default: dry-run)")
    ap.add_argument("--model-onnx", type=Path, default=Path(__file__).resolve().parent.parent / "models" / "omniparser-icon-320.onnx")
    args = ap.parse_args()

    op = ThreeSpeedOperator(dry_run=not args.execute, model_path=args.model_onnx)
    obs = op.observe(active_window=False, diff_only=False, include_ocr=True, note=f"goal:{args.goal}")
    print(f"[Perception] npu={obs['npu_connected']} timings={obs['timings']} elements={len(obs['elements'])}")

    payload = {
        "model": args.model,
        "temperature": 0.0,
        "max_tokens": 64,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": f"Goal: {args.goal}\n\nScreen ({obs['screen_size']}):\n{obs['text']}"},
        ],
    }

    t0 = time.perf_counter()
    with httpx.Client(timeout=60.0) as client:
        resp = client.post(args.api, json=payload)
        resp.raise_for_status()
        data = resp.json()
    llm_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    content = data["choices"][0]["message"]["content"].strip()
    print(f"[Qwen4 Loom] {llm_ms} ms -> {content}")

    try:
        cmd = json.loads(content)
    except json.JSONDecodeError:
        print("[Operator] Non-JSON reply; not executing.")
        return

    action = cmd.get("action")
    if action == "click_element" and "id" in cmd:
        print("[Operator]", op.click_element(int(cmd["id"])))
    elif action == "hold_key" and "key" in cmd:
        rec = op.input.hold_key(str(cmd["key"]), int(cmd.get("hold_ms", 80)))
        print("[Operator]", rec)
    elif action == "type_text" and "text" in cmd:
        rec = op.input.type_text(str(cmd["text"]))
        print("[Operator]", rec)
    else:
        print("[Operator] Action:", cmd)


if __name__ == "__main__":
    main()
