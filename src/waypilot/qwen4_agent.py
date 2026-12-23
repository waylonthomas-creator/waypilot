#!/usr/bin/env python3
"""Multi-turn Qwen4-35B-A3B-Uncensored (Loom / Lemonade) Desktop & Game Control Agent.

Combines fast XDNA 2 NPU OmniParser v2 Set-of-Marks + PipeWire (~3 ms) + Qwen4's
native `vision-mtp` so both text buttons AND unlabeled icons (Chrome, Start menu,
taskbar apps, game icons) are clicked accurately on the first try.

Usage (dry-run by default; pass --execute to allow live mouse/keyboard input):
  PYTHONPATH=src .venv/bin/python src/qwen4_agent.py "Click the Chrome icon"
  PYTHONPATH=src .venv/bin/python src/qwen4_agent.py --execute "Click the Start button"
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw

from waypilot.config import load_config
from waypilot.control_bus import publish_toast
from waypilot.flm_vision_client import FlmVisionClient
from waypilot.reflex_engine import ThreeSpeedOperator

SYSTEM_PROMPT = """You are a fast, precise local Linux KDE desktop & game control operator running on Qwen4-35B-A3B.

How to choose the right perception tool:
1. If the user asks to click an ICON, LOGO, taskbar app (Chrome, Start/CachyOS menu, Dolphin/File Manager, Lemonade, tray icon), or visual element without clear text:
   - Call `see_screen(region="taskbar")` for bottom taskbar/panel icons, OR `see_screen(region="full")` for general visual UI.
   - `see_screen` returns an image annotated with XDNA 2 NPU Set-of-Marks numbered boxes `[id]`, a **red dot** at each box's exact click center, PLUS pixel coordinate ticks along the top edge.
   - Check where the **red dot** sits! Only call `click_element(element_id=id)` if the red dot lands squarely on the exact icon you want.
   - If a box merges two adjacent icons and the red dot is NOT on your target icon (for example, the Start/CachyOS logo on the far left of a wide box), read the target icon's exact X coordinate from the top ruler and call `click_xy(x, y)` directly on the icon!
2. If the user asks for a labeled text button/menu or screen summary, call `get_screen_state(include_ocr=true)`.
3. NEVER guess blindly between unlabeled `ui_icon` IDs — call `see_screen` to look!
4. Stop immediately once the click/action succeeds. Keep your final reply to one brief sentence."""

TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "see_screen",
            "description": "Capture screen via PipeWire (~3 ms), overlay XDNA 2 NPU numbered UI boxes [id] and pixel x/y ruler ticks, and show you the annotated image directly. Use region='taskbar' for bottom panel/start/Chrome/app icons, 'top' for title/toolbars, or 'full' for the whole screen.",
            "parameters": {
                "type": "object",
                "properties": {
                    "region": {
                        "type": "string",
                        "enum": ["full", "taskbar", "top", "left_sidebar"],
                        "default": "full",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_screen_state",
            "description": "Fast text-only observation via PipeWire + AT-SPI2 + XDNA 2 NPU OmniParser + optional OCR. Keep active_window=false for 3 ms PipeWire capture.",
            "parameters": {
                "type": "object",
                "properties": {
                    "diff_only": {"type": "boolean", "default": False},
                    "include_ocr": {"type": "boolean", "default": True},
                    "active_window": {"type": "boolean", "default": False},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_screen_flm",
            "description": "Ask Option A FastFlowLM NPU VLM (when active) to visually analyze the screen.",
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string"},
                    "element_id": {"type": "integer"},
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "click_element",
            "description": "Click the center of an element ID from the latest see_screen() or get_screen_state().",
            "parameters": {
                "type": "object",
                "properties": {
                    "element_id": {"type": "integer"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                    "double": {"type": "boolean", "default": False},
                },
                "required": ["element_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "click_xy",
            "description": "Click exact full-screen physical pixel coordinates (x, y) in [0..2560, 0..1600]. Use when an icon isn't boxed individually or two icons share one box.",
            "parameters": {
                "type": "object",
                "properties": {
                    "x": {"type": "integer"},
                    "y": {"type": "integer"},
                    "button": {"type": "string", "enum": ["left", "right", "middle"], "default": "left"},
                    "double": {"type": "boolean", "default": False},
                    "label": {"type": "string", "default": ""},
                },
                "required": ["x", "y"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "hold_key",
            "description": "Press and hold a key or '+' combo (e.g. 'w', 'space', 'super', 'ctrl+s') for hold_ms ms.",
            "parameters": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "hold_ms": {"type": "integer", "default": 80},
                },
                "required": ["key"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "type_text",
            "description": "Type ASCII text into the focused input field.",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_reflex_procedure",
            "description": "Execute a compiled-once sequence of steps (hold_key, click_label, click_xy, move_rel, wait_ms) at native speed.",
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {"type": "array", "items": {"type": "object"}},
                    "max_iterations": {"type": "integer", "default": 1},
                },
                "required": ["steps"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_repro_bundle",
            "description": "Dump the rolling 45s frame/input debug ring buffer to disk for bug investigation.",
            "parameters": {
                "type": "object",
                "properties": {"reason": {"type": "string", "default": "bug_capture"}},
            },
        },
    },
]


def _to_bool(val: Any, default: bool = False) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    if val is None:
        return default
    return bool(val)


def _detect_tiled_region(
    op: ThreeSpeedOperator,
    img: Image.Image,
    crop_box: tuple[int, int, int, int],
) -> tuple[list[Any], float]:
    """Run XDNA 2 NPU OmniParser on 640x640 tiles across a strip/region for 4x sharper small-icon detection."""
    from waypilot.xdna_vision_client import ScreenElement

    det = op.parser.detector
    if det is None or not op.parser.npu_detector_connected:
        return op.last_elements, 0.0

    w, h = img.size
    cx1, cy1, cx2, cy2 = crop_box
    is_omni = det.model_path is not None and "omniparser" in det.model_path.name.lower()
    labels = ["ui_icon", "unused"] if is_omni else None
    thresh = 0.28 if is_omni else 0.35

    tile_size = 640
    # Build square tiles covering crop_box
    raw_boxes: list[tuple[float, int, int, int, int, str]] = []
    total_ms = 0.0
    y_starts = [max(0, min(h - tile_size, cy1))]
    if cy2 - cy1 > tile_size:
        y_starts = list(range(cy1, cy2, tile_size - 64))
    x_starts = list(range(cx1, max(cx1 + 1, cx2 - 64), tile_size - 64))
    if not x_starts:
        x_starts = [cx1]

    for ty in y_starts:
        ty0 = max(0, min(h - tile_size, ty))
        ty1 = min(h, ty0 + tile_size)
        for tx in x_starts:
            tx0 = max(0, min(w - tile_size, tx))
            tx1 = min(w, tx0 + tile_size)
            tile = img.crop((tx0, ty0, tx1, ty1))
            dets, ms = det.detect(tile, score_threshold=thresh, labels=labels)
            total_ms += ms
            for d in dets:
                bx1, by1, bx2, by2 = d["bbox"]
                ax1, ay1, ax2, ay2 = bx1 + tx0, by1 + ty0, bx2 + tx0, by2 + ty0
                mcx, mcy = (ax1 + ax2) // 2, (ay1 + ay2) // 2
                if cx1 <= mcx <= cx2 and cy1 <= mcy <= cy2:
                    raw_boxes.append((d["score"], ax1, ay1, ax2, ay2, d["label"]))

    # Deduplicate overlapping tile hits (simple center/IoU NMS)
    raw_boxes.sort(key=lambda r: r[0], reverse=True)
    kept: list[tuple[float, int, int, int, int, str]] = []
    for cand in raw_boxes:
        _, ax1, ay1, ax2, ay2, _ = cand
        dup = False
        for _, bx1, by1, bx2, by2, _ in kept:
            ix1, iy1 = max(ax1, bx1), max(ay1, by1)
            ix2, iy2 = min(ax2, bx2), min(ay2, by2)
            inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
            area_a = max(1, (ax2 - ax1) * (ay2 - ay1))
            area_b = max(1, (bx2 - bx1) * (by2 - by1))
            if inter / min(area_a, area_b) > 0.45:
                dup = True
                break
        if not dup:
            kept.append(cand)

    # Sort left-to-right, top-to-bottom so IDs are intuitive
    kept.sort(key=lambda r: (r[2] // 40, r[1]))
    elements: list[ScreenElement] = []
    for idx, (score, x1, y1, x2, y2, label) in enumerate(kept, start=1):
        elements.append(ScreenElement(
            id=idx, kind="object", label=label,
            cx=(x1 + x2) // 2, cy=(y1 + y2) // 2,
            bbox=(x1, y1, x2, y2), score=score,
        ))
    return elements, round(total_ms, 2)


def _render_som_image(op: ThreeSpeedOperator, region: str) -> tuple[str, str]:
    """Capture screen + run XDNA 2 NPU OmniParser (tiled 4x res for taskbar/bars) + draw Set-of-Marks."""
    img, cap_ms = op.capturer.capture(active_window=False)
    op.input.screen_width, op.input.screen_height = img.size
    op.last_image = img
    w, h = img.size

    if region == "taskbar":
        crop_box = (0, max(0, h - 130), w, h)
    elif region == "top":
        crop_box = (0, 0, w, min(h, 240))
    elif region == "left_sidebar":
        crop_box = (0, 0, min(w, 520), h)
    else:
        crop_box = (0, 0, w, h)

    if region in ("taskbar", "top", "left_sidebar"):
        elements, npu_ms = _detect_tiled_region(op, img, crop_box)
        op.last_elements = elements
        timings = {"capture_ms": cap_ms, "capture_source": op.capturer.last_source, "xdna_tiled_ms": npu_ms}
    else:
        obs = op.observe(image=img, active_window=False, diff_only=False, include_ocr=False, include_atspi=False, note=f"see:{region}")
        elements = op.last_elements
        timings = obs["timings"]
        timings["capture_ms"] = cap_ms

    annot = img.copy()
    draw = ImageDraw.Draw(annot)
    for el in elements:
        x1, y1, x2, y2 = el.bbox
        draw.rectangle([x1, y1, x2, y2], outline=(0, 240, 255), width=3)
        draw.ellipse([el.cx - 4, el.cy - 4, el.cx + 4, el.cy + 4], fill=(255, 40, 40), outline=(255, 255, 255), width=1)
        tag = str(el.id)
        bw = 10 + 8 * len(tag)
        by = max(crop_box[1], y1 - 22)
        draw.rectangle([x1, by, x1 + bw, by + 20], fill=(0, 0, 0))
        draw.text((x1 + 4, by + 4), tag, fill=(255, 255, 0))

    cx1, cy1, cx2, cy2 = crop_box
    cropped = annot.crop(crop_box)

    # Add top coordinate ruler strip so Qwen4 can also read exact physical X pixels
    ruler_h = 26
    canvas = Image.new("RGB", (cropped.width, cropped.height + ruler_h), (12, 14, 20))
    canvas.paste(cropped, (0, ruler_h))
    rdraw = ImageDraw.Draw(canvas)
    step_x = 100 if region == "taskbar" else 200
    for x in range(0, cropped.width, step_x):
        abs_x = cx1 + x
        rdraw.line([(x, 0), (x, ruler_h)], fill=(0, 220, 255), width=1)
        rdraw.text((x + 3, 6), str(abs_x), fill=(255, 255, 255))

    max_w = 1800 if region == "taskbar" else 1152
    if canvas.width > max_w:
        scale = max_w / canvas.width
        canvas = canvas.resize((max_w, max(1, int(canvas.height * scale))), Image.Resampling.BILINEAR)

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=88)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    lines = [el.to_compact_line() for el in elements]
    summary = (
        f"Annotated {region} image (full_screen={w}x{h}, crop=({cx1},{cy1},{cx2},{cy2}), "
        f"timings={timings}).\n"
        f"XDNA 2 NPU boxes in this region ({len(lines)}):\n" + ("\n".join(lines) or "(none)")
    )
    return summary, b64


def _render_zoom_image(op: ThreeSpeedOperator, center_x: int, center_y: int, size: int = 640) -> tuple[str, str]:
    """2-stage precision zoom: crop a size x size region around (center_x, center_y),
    run 4x-res XDNA 2 NPU OmniParser on it, and draw numbered boxes + X & Y pixel rulers.
    """
    from waypilot.xdna_vision_client import ScreenElement

    img, cap_ms = op.capturer.capture(active_window=False)
    op.input.screen_width, op.input.screen_height = img.size
    op.last_image = img
    w, h = img.size

    size = max(240, min(1280, int(size)))
    half = size // 2
    x0 = max(0, min(w - size, int(center_x) - half))
    y0 = max(0, min(h - size, int(center_y) - half))
    x1 = min(w, x0 + size)
    y1 = min(h, y0 + size)
    tile = img.crop((x0, y0, x1, y1))

    det = op.parser.detector
    elements: list[ScreenElement] = []
    npu_ms = -1.0
    if det is not None and op.parser.npu_detector_connected:
        is_omni = det.model_path is not None and "omniparser" in det.model_path.name.lower()
        labels = ["ui_icon", "unused"] if is_omni else None
        dets, ms = det.detect(tile, score_threshold=0.22 if is_omni else 0.30, labels=labels)
        npu_ms = round(ms, 2)
        dets.sort(key=lambda d: (d["bbox"][1] // 30, d["bbox"][0]))
        for idx, d in enumerate(dets, start=1):
            bx1, by1, bx2, by2 = d["bbox"]
            ax1, ay1, ax2, ay2 = bx1 + x0, by1 + y0, bx2 + x0, by2 + y0
            elements.append(ScreenElement(
                id=idx, kind="object", label=d["label"],
                cx=(ax1 + ax2) // 2, cy=(ay1 + ay2) // 2,
                bbox=(ax1, ay1, ax2, ay2), score=d["score"],
            ))
    op.last_elements = elements

    annot = tile.copy()
    draw = ImageDraw.Draw(annot)
    for el in elements:
        lx1, ly1, lx2, ly2 = el.bbox[0] - x0, el.bbox[1] - y0, el.bbox[2] - x0, el.bbox[3] - y0
        lcx, lcy = el.cx - x0, el.cy - y0
        draw.rectangle([lx1, ly1, lx2, ly2], outline=(0, 240, 255), width=2)
        draw.ellipse([lcx - 4, lcy - 4, lcx + 4, lcy + 4], fill=(255, 40, 40), outline=(255, 255, 255), width=1)
        tag = str(el.id)
        bw = 10 + 7 * len(tag)
        by = max(0, ly1 - 20)
        draw.rectangle([lx1, by, lx1 + bw, by + 18], fill=(0, 0, 0))
        draw.text((lx1 + 3, by + 3), tag, fill=(255, 255, 0))

    # Add top X ruler + left Y ruler in exact full-screen physical pixels
    ruler_top = 24
    ruler_left = 44
    canvas = Image.new("RGB", (annot.width + ruler_left, annot.height + ruler_top), (12, 14, 20))
    canvas.paste(annot, (ruler_left, ruler_top))
    rdraw = ImageDraw.Draw(canvas)
    for dx in range(0, annot.width, 80):
        rdraw.line([(ruler_left + dx, 0), (ruler_left + dx, ruler_top)], fill=(0, 220, 255), width=1)
        rdraw.text((ruler_left + dx + 3, 5), str(x0 + dx), fill=(255, 255, 255))
    for dy in range(0, annot.height, 80):
        rdraw.line([(0, ruler_top + dy), (ruler_left, ruler_top + dy)], fill=(0, 220, 255), width=1)
        rdraw.text((3, ruler_top + dy + 3), str(y0 + dy), fill=(255, 255, 255))

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=90)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    lines = [el.to_compact_line() for el in elements]
    summary = (
        f"Zoomed {size}x{size} region crop=({x0},{y0},{x1},{y1}) on {w}x{h} screen "
        f"(capture={cap_ms}ms, npu_zoom={npu_ms}ms).\n"
        f"High-res XDNA 2 NPU boxes ({len(lines)} — IDs map directly to full-screen coords):\n"
        + ("\n".join(lines) or "(none — read exact X/Y from the rulers and call click_xy)")
    )
    return summary, b64


def dispatch_tool(
    op: ThreeSpeedOperator,
    flm: FlmVisionClient,
    name: str,
    args: dict[str, Any],
) -> tuple[str, str | None]:
    """Returns (text_result, optional_base64_jpeg_to_attach)."""
    if name == "see_screen":
        region = str(args.get("region", "full"))
        summary, b64 = _render_som_image(op, region)
        return summary, b64
    if name == "get_screen_state":
        obs = op.observe(
            active_window=_to_bool(args.get("active_window"), False),
            diff_only=_to_bool(args.get("diff_only"), False),
            include_ocr=_to_bool(args.get("include_ocr"), True),
        )
        return f"screen={obs['screen_size']} npu={obs['npu_connected']} timings={obs['timings']}\n{obs['text']}", None
    if name == "analyze_screen_flm":
        if not flm.is_online():
            return json.dumps({"error": "Option A FastFlowLM is not running; use see_screen() instead."}), None
        el_id = args.get("element_id")
        if el_id is not None and op.last_image is not None:
            el = op.find_element(int(el_id))
            w, h = op.last_image.size
            x1, y1, x2, y2 = el.bbox
            img = op.last_image.crop((max(0, x1 - 24), max(0, y1 - 24), min(w, x2 + 24), min(h, y2 + 24)))
        else:
            img, _ = op.capturer.capture()
        return json.dumps(flm.analyze_image(img, str(args["prompt"]))), None
    if name == "click_element":
        return json.dumps(op.click_element(
            int(args["element_id"]),
            button=str(args.get("button", "left")),
            double=_to_bool(args.get("double"), False),
        )), None
    if name == "click_xy":
        rec = op.input.click_abs(
            int(args["x"]),
            int(args["y"]),
            button=str(args.get("button", "left")),
            double=_to_bool(args.get("double"), False),
            label=str(args.get("label", "")) or f"({args['x']},{args['y']})",
        )
        return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}), None
    if name == "hold_key":
        rec = op.input.hold_key(str(args["key"]), hold_ms=int(args.get("hold_ms", 80)))
        return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}), None
    if name == "type_text":
        rec = op.input.type_text(str(args["text"]))
        return json.dumps({"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}), None
    if name == "run_reflex_procedure":
        return json.dumps(op.run_reflex_procedure(list(args["steps"]), max_iterations=int(args.get("max_iterations", 1)))), None
    if name == "save_repro_bundle":
        p = op.ring.dump_repro_bundle(op.repro_root, reason=str(args.get("reason", "bug_capture")))
        return json.dumps({"bundle_path": str(p)}), None
    return json.dumps({"error": f"Unknown tool: {name}"}), None


def main() -> None:
    cfg = load_config()
    ap = argparse.ArgumentParser(description="Qwen4-35B-A3B Loom Multi-Turn Desktop/Game Agent")
    ap.add_argument("goal", help="Task for Qwen4")
    ap.add_argument("--api", default=cfg.llm.api_url)
    ap.add_argument("--model", default=cfg.llm.model)
    ap.add_argument("--max-turns", type=int, default=cfg.llm.max_turns)
    ap.add_argument("--execute", action="store_true", help="Enable live uinput clicks/keys (default: dry-run)")
    ap.add_argument("--model-onnx", type=Path, default=cfg.option_b_onnx)
    args = ap.parse_args()

    op = ThreeSpeedOperator(
        zmq_endpoint=cfg.npu.option_b_zmq,
        dry_run=not args.execute,
        model_path=args.model_onnx,
        repro_root=cfg.paths.repro_dir,
    )
    flm = FlmVisionClient(base_url=cfg.npu.option_a_url)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": args.goal},
    ]

    print(f"[Agent] model={args.model} dry_run={not args.execute} optB_npu={op.parser.npu_detector_connected} optA_flm={flm.is_online()}")
    with httpx.Client(timeout=120.0) as client:
        for turn in range(1, args.max_turns + 1):
            t0 = time.perf_counter()
            resp = client.post(
                args.api,
                json={
                    "model": args.model,
                    "messages": messages,
                    "tools": TOOLS_SCHEMA,
                    "temperature": 0.1,
                    "max_tokens": 512,
                },
            )
            resp.raise_for_status()
            msg = resp.json()["choices"][0]["message"]
            llm_ms = round((time.perf_counter() - t0) * 1000.0, 1)
            messages.append(msg)

            tool_calls = msg.get("tool_calls") or []
            if not tool_calls:
                final_txt = msg.get("content", "").strip()
                print(f"\n[Turn {turn} | {llm_ms} ms] FINAL:\n{final_txt}")
                if final_txt:
                    publish_toast(f"Qwen4: {final_txt.splitlines()[0][:100]}", level="ok", duration_s=5.0)
                break

            print(f"[Turn {turn} | {llm_ms} ms] {len(tool_calls)} tool call(s):")
            pending_images: list[tuple[str, str]] = []
            for tc in tool_calls:
                fn = tc["function"]["name"]
                raw_args = tc["function"].get("arguments") or "{}"
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                print(f"  -> {fn}({parsed_args})")
                publish_toast(f"Qwen4 -> {fn}({json.dumps(parsed_args)[:60]})", level="info", duration_s=3.0)
                result, img_b64 = dispatch_tool(op, flm, fn, parsed_args)
                print(f"  <- {result[:200]}{'...' if len(result) > 200 else ''}")
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "content": result,
                })
                if img_b64:
                    pending_images.append((fn, img_b64))

            # Attach Set-of-Marks annotated image(s) as a multimodal user message for Qwen4 vision-mtp
            if pending_images:
                content_parts: list[dict[str, Any]] = [
                    {"type": "text", "text": "Here is the annotated Set-of-Marks image with numbered NPU boxes and top pixel X ruler. Now execute the exact click."}
                ]
                for _fn, b64 in pending_images:
                    content_parts.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
                messages.append({"role": "user", "content": content_parts})


if __name__ == "__main__":
    main()
