"""Saved Reflex Workflows ("Macros") stored in ~/.config/waypilot/workflows.json.

Lets users save any repeatable desktop/browser routine by name and replay it
deterministically at native OS/uinput/CDP speed (zero per-step LLM latency!) via:
  - Command bar: ``/run <name>``
  - Voice / Qwen4: ``run_workflow(name="...")``
  - CLI: ``waypilot workflow list | run <name> | delete <name>``
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from waypilot.browser_cdp import browser_navigate, browser_switch_tab
from waypilot.config import CONFIG_DIR, live_execution_allowed
from waypilot.control_bus import is_emergency_stopped, publish_toast
from waypilot.desktop_ops import focus_window, launch_app, open_url, wrong_window

if TYPE_CHECKING:
    from waypilot.reflex_engine import ThreeSpeedOperator

WORKFLOWS_PATH = CONFIG_DIR / "workflows.json"

SUPPORTED_OPS = {
    "launch_app",
    "focus_window",
    "open_url",
    "paste_text",
    "type_text",
    "hold_key",
    "scroll",
    "click_xy",
    "drag",
    "wait_ms",
    "browser_navigate",
    "browser_switch_tab",
    "toast",
}


def normalize_workflow_name(name: str) -> str:
    return re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-")[:64]


def _load_raw() -> dict[str, dict[str, Any]]:
    if not WORKFLOWS_PATH.is_file():
        return {}
    try:
        data = json.loads(WORKFLOWS_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_raw(data: dict[str, dict[str, Any]]) -> None:
    WORKFLOWS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = WORKFLOWS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, WORKFLOWS_PATH)


def list_workflows() -> list[dict[str, Any]]:
    data = _load_raw()
    out: list[dict[str, Any]] = []
    for key in sorted(data.keys()):
        wf = data[key]
        out.append({
            "name": wf.get("name", key),
            "slug": key,
            "description": wf.get("description", ""),
            "step_count": len(wf.get("steps", [])),
            "steps": wf.get("steps", []),
        })
    return out


def get_workflow(name: str) -> dict[str, Any] | None:
    data = _load_raw()
    slug = normalize_workflow_name(name)
    if slug in data:
        return data[slug]
    low = name.strip().lower()
    for k, wf in data.items():
        if low == k.lower() or low == str(wf.get("name", "")).lower():
            return wf
    for k, wf in data.items():
        if low in k.lower() or low in str(wf.get("name", "")).lower():
            return wf
    return None


def save_workflow(name: str, description: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
    slug = normalize_workflow_name(name)
    if not slug:
        return {"ok": False, "error": "Workflow name must contain letters or numbers"}
    if not isinstance(steps, list) or not steps:
        return {"ok": False, "error": "Workflow must include at least one step"}

    clean_steps: list[dict[str, Any]] = []
    for idx, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            return {"ok": False, "error": f"Step {idx} must be a JSON object"}
        op_name = str(step.get("op", "")).strip().lower()
        if op_name not in SUPPORTED_OPS:
            return {
                "ok": False,
                "error": f"Step {idx} has unsupported op {op_name!r}. Supported: {sorted(SUPPORTED_OPS)}",
            }
        clean = dict(step)
        clean["op"] = op_name
        clean_steps.append(clean)

    data = _load_raw()
    data[slug] = {
        "name": name.strip(),
        "slug": slug,
        "description": str(description).strip()[:200],
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "steps": clean_steps,
    }
    _save_raw(data)
    return {
        "ok": True,
        "saved": slug,
        "step_count": len(clean_steps),
        "run_hint": f"/run {slug}",
    }


def delete_workflow(name: str) -> dict[str, Any]:
    data = _load_raw()
    slug = normalize_workflow_name(name)
    if slug in data:
        data.pop(slug)
        _save_raw(data)
        return {"ok": True, "deleted": slug}
    return {"ok": False, "error": f"No workflow named {name!r}", "available": sorted(data.keys())}


def _run_step(
    step: dict[str, Any],
    wf: dict[str, Any],
    op: ThreeSpeedOperator,
    dry_run: bool,
    cdp_url: str | None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Execute one workflow step and return its result (``ok`` is False when it failed)."""
    kind = step["op"]
    if step.get("window") and kind in ("paste_text", "type_text", "hold_key") and not dry_run:
        if (why := wrong_window(str(step["window"]))) is not None:
            return {"ok": False, "error": why}
    if kind == "wait_ms":
        ms = max(0, min(15000, int(step.get("ms", 250))))
        if not dry_run:
            end = time.monotonic() + ms / 1000.0
            while time.monotonic() < end and not (cancel_event and cancel_event.is_set()) and not is_emergency_stopped():
                time.sleep(min(0.05, max(0.0, end - time.monotonic())))
        res = {"ok": True, "waited_ms": ms, "dry_run": dry_run}
    elif kind == "launch_app":
        q = str(step.get("query", ""))
        res = {"ok": True, "dry_run": True, "would_launch": q} if dry_run else launch_app(q)
    elif kind == "focus_window":
        q = str(step.get("query", ""))
        res = {"ok": True, "dry_run": True, "would_focus": q} if dry_run else focus_window(q)
    elif kind == "open_url":
        u = str(step.get("url", ""))
        res = {"ok": True, "dry_run": True, "would_open": u} if dry_run else open_url(u)
    elif kind == "browser_navigate":
        u = str(step.get("url", ""))
        if dry_run:
            res = {"ok": True, "dry_run": True, "would_navigate": u}
        else:
            res = browser_navigate(u, tab_query=step.get("tab_query"), new_tab=bool(step.get("new_tab", False)), cdp_url=cdp_url)
    elif kind == "browser_switch_tab":
        q = step.get("query", "")
        res = {"ok": True, "dry_run": True, "would_switch_tab": q} if dry_run else browser_switch_tab(q, cdp_url=cdp_url)
    elif kind == "paste_text":
        rec = op.input.paste_text(str(step.get("text", "")))
        if step.get("press_enter") and not dry_run:
            time.sleep(0.04)
            op.input.hold_key("enter", hold_ms=40)
        res = {"ok": True, "action": rec.action, "dry_run": rec.dry_run}
    elif kind == "type_text":
        rec = op.input.type_text(str(step.get("text", "")))
        res = {"ok": True, "action": rec.action, "dry_run": rec.dry_run}
    elif kind == "hold_key":
        rec = op.input.hold_key(str(step.get("key", "")), hold_ms=int(step.get("hold_ms", 60)))
        res = {"ok": True, "action": rec.action, "dry_run": rec.dry_run}
    elif kind == "scroll":
        rec = op.input.scroll(
            int(step.get("clicks", -3)),
            x=int(step["x"]) if step.get("x") is not None else None,
            y=int(step["y"]) if step.get("y") is not None else None,
        )
        res = {"ok": True, "action": rec.action, "dry_run": rec.dry_run}
    elif kind == "click_xy":
        rec = op.input.click_abs(
            int(step["x"]),
            int(step["y"]),
            button=str(step.get("button", "left")),
            double=bool(step.get("double", False)),
            label=str(step.get("label", wf["slug"])),
        )
        res = {"ok": True, "action": rec.action, "dry_run": rec.dry_run}
    elif kind == "drag":
        rec = op.input.drag_abs(
            int(step["x1"]), int(step["y1"]), int(step["x2"]), int(step["y2"]),
            duration_ms=int(step.get("duration_ms", 260)),
        )
        res = {"ok": True, "action": rec.action, "dry_run": rec.dry_run}
    elif kind == "toast":
        msg = str(step.get("message") or step.get("text") or wf["name"])
        publish_toast(msg, level="ok", duration_s=3.5)
        res = {"ok": True, "toast": msg}
    else:
        res = {"ok": False, "error": f"Unknown op {kind!r}"}
    return res


def _interrupted(wf: dict[str, Any], results: list[dict[str, Any]], completed: int) -> dict[str, Any]:
    return {
        "ok": False,
        "interrupted": True,
        "workflow": wf["slug"],
        "completed_steps": completed,
        "results": results,
    }


def run_workflow(
    name: str,
    op: ThreeSpeedOperator,
    dry_run: bool = False,
    cdp_url: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Replay a saved workflow deterministically without LLM calls.

    Stops at the first step that fails and returns ``ok: False`` with
    ``failed_step``, ``failed_op`` and ``error``.
    """
    wf = get_workflow(name)
    if wf is None:
        return {
            "ok": False,
            "error": f"Workflow {name!r} not found",
            "available": sorted(_load_raw().keys()),
        }

    dry_run = dry_run or not live_execution_allowed()
    t0 = time.perf_counter()
    prev_dry = op.input.dry_run_requested
    op.input.dry_run = dry_run
    results: list[dict[str, Any]] = []
    publish_toast(f"Workflow '{wf['slug']}' ({len(wf['steps'])} steps)...", level="info", duration_s=3.5)

    try:
        for idx, step in enumerate(wf["steps"], start=1):
            if (cancel_event and cancel_event.is_set()) or (not dry_run and is_emergency_stopped()):
                return _interrupted(wf, results, completed=len(results))
            kind = str(step.get("op", "")) if isinstance(step, dict) else ""
            try:
                res = _run_step(step, wf, op, dry_run, cdp_url, cancel_event)
            except KeyError as ex:
                res = {"ok": False, "error": f"Missing required field {ex}"}
            except Exception as ex:
                res = {"ok": False, "error": str(ex) or type(ex).__name__}

            results.append({"step": idx, "op": kind, "result": res})
            if not res.get("ok"):
                if not dry_run and is_emergency_stopped():
                    # Input is blocked because the user hit stop; keep the stop toast on screen.
                    return _interrupted(wf, results, completed=idx - 1)
                reason = str(res.get("error") or res.get("detail") or "step reported failure")
                error = f"Step {idx} ({kind or 'unknown'}) failed: {reason}"
                publish_toast(f"Workflow '{wf['slug']}' stopped. {error}", level="danger", duration_s=6.0)
                return {
                    "ok": False,
                    "error": error,
                    "workflow": wf["slug"],
                    "dry_run": dry_run,
                    "failed_step": idx,
                    "failed_op": kind,
                    "completed_steps": idx - 1,
                    "total_steps": len(wf["steps"]),
                    "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                    "results": results,
                }
    finally:
        op.input.dry_run = prev_dry

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    publish_toast(f"Workflow '{wf['slug']}' done ({elapsed_ms:.0f} ms)", level="ok", duration_s=3.5)
    return {
        "ok": True,
        "workflow": wf["slug"],
        "description": wf.get("description", ""),
        "dry_run": dry_run,
        "steps_run": len(results),
        "elapsed_ms": elapsed_ms,
        "results": results,
    }
