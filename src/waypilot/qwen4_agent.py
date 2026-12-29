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
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import time
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from PIL import Image, ImageDraw

from waypilot.action_check import step_text
from waypilot.capture import ScreenCapturer
from waypilot.config import load_config
from waypilot.control_bus import has_visible_dev_boxes, publish_dev_boxes, publish_toast, temporarily_hide_dev_boxes
from waypilot.flm_vision_client import FlmVisionClient
from waypilot.ocr_lines import read_items
from waypilot.reflex_engine import ThreeSpeedOperator
from waypilot.screen_map import ScreenMap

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


def _capture_clean_frame(op: ThreeSpeedOperator) -> tuple[Image.Image, float]:
    """Capture screen via PipeWire; briefly hides live dev boxes first to prevent feedback loops."""
    if temporarily_hide_dev_boxes(hide_s=0.30):
        time.sleep(0.08)
    return op.capturer.capture(active_window=False)


OCR_WIDTH = 1920  # wider pictures are made this wide before reading; small text is unreadable below it


def _detect_ocr_region(
    op: ThreeSpeedOperator,
    img: Image.Image,
    crop_box: tuple[int, int, int, int],
    like_full: bool = False,
) -> tuple[list[Any], float]:
    """Run fast Zen 5 RapidOCR on crop_box (downscaled <=1920px wide) and return full-screen ScreenElements.

    like_full: read at the size that the whole picture would have, so that a part gives the same texts as the whole.
    """
    from waypilot.xdna_vision_client import ScreenElement

    cx1, cy1, cx2, cy2 = crop_box
    sub = img.crop(crop_box).convert("RGB")
    sw, sh = sub.size
    if (wide := img.width if like_full else sw) > OCR_WIDTH:
        scale = OCR_WIDTH / wide
        ocr_img = sub.resize((max(1, round(sw * scale)), max(1, round(sh * scale))), Image.Resampling.BILINEAR)
        inv = 1.0 / scale
    else:
        ocr_img = sub
        inv = 1.0

    t0 = time.perf_counter()
    items = read_items(op.parser.ocr, np.asarray(ocr_img), inv, (cx1, cy1))
    ocr_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    out: list[ScreenElement] = []
    for item in items:
        x1, y1, x2, y2 = item.bbox
        if (x2 - x1) < 8 or (y2 - y1) < 8:
            continue
        out.append(ScreenElement(
            id=0,
            kind="text",
            label=item.text[:160],
            cx=(x1 + x2) // 2,
            cy=(y1 + y2) // 2,
            bbox=item.bbox,
            score=item.score,
            letters=item.letters[:160],
        ))
    return out, ocr_ms


def make_screen_map(op: ThreeSpeedOperator) -> ScreenMap:
    """A map with its own capturer, so that looking ahead never changes what a running request has seen."""
    capturer = ScreenCapturer()

    def capture() -> Image.Image | None:
        if has_visible_dev_boxes():
            return None  # they would be read as part of the screen
        frame = capturer._try_pipewire_shm()  # never a screenshot tool, which could show
        return frame[0] if frame else None

    return ScreenMap(
        read_text=lambda img, box: _detect_ocr_region(op, img, box, like_full=True),
        read_icons=lambda img: _icons(op, img),
        capture=capture,
        stamp=ScreenCapturer.frame_stamp,
    )


def _icons(op: ThreeSpeedOperator, img: Image.Image) -> tuple[list[Any], float]:
    elements, timings = op._parse_fast(img, include_ocr=False)
    return elements, float(timings.get("xdna_yolo_ms", -1.0))


def _merge_npu_and_ocr(npu_elements: list[Any], ocr_elements: list[Any]) -> list[Any]:
    """Merge XDNA 2 NPU icon boxes + RapidOCR text boxes cleanly without duplicates."""
    from waypilot.xdna_vision_client import ScreenElement

    merged: list[ScreenElement] = [
        ScreenElement(
            id=0,
            kind=el.kind,
            label=el.label,
            cx=el.cx,
            cy=el.cy,
            bbox=el.bbox,
            score=el.score,
        )
        for el in npu_elements
    ]

    inside: dict[int, list[ScreenElement]] = {}  # the texts within each icon box
    boxes = list(merged)
    for ocr_el in ocr_elements:
        matched_parent: ScreenElement | None = None
        for obj in boxes:
            if obj.kind != "object":
                continue
            ox1, oy1, ox2, oy2 = obj.bbox
            area = max(1, (ox2 - ox1) * (oy2 - oy1))
            if area > 140000:
                continue
            if ox1 - 6 <= ocr_el.cx <= ox2 + 6 and oy1 - 6 <= ocr_el.cy <= oy2 + 6:
                matched_parent = obj
                break
        if matched_parent is not None:
            inside.setdefault(id(matched_parent), []).append(ocr_el)
        else:
            merged.append(ocr_el)
    for box in boxes:
        texts = inside.get(id(box), [])
        if len(texts) == 1 and box.label == "ui_icon":
            box.label = f"ui_icon:{texts[0].label[:64]}"
        elif len(texts) > 1:  # a group, such as a row of links: each text is a target of its own
            merged.extend(texts)

    merged.sort(key=lambda el: (el.bbox[1] // 36, el.bbox[0]))
    for idx, el in enumerate(merged, start=1):
        el.id = idx
    return merged


def _render_som_image(
    op: ThreeSpeedOperator,
    region: str,
    include_ocr: bool = True,
    publish_dev_force: bool = False,
    dev_duration_s: float = 15.0,
) -> tuple[str, str]:
    """Capture screen + run XDNA 2 NPU OmniParser (parallel with RapidOCR text boxes) + draw X/Y rulers & grid."""
    img, cap_ms = _capture_clean_frame(op)
    op.input.frame = op.capturer.last_frame
    op.last_image = img
    w, h = img.size

    if region == "taskbar":
        crop_box = (0, max(0, h - 130), w, h)
    elif region == "top":
        crop_box = (0, 0, w, min(h, 300))
    elif region == "left_sidebar":
        crop_box = (0, 0, min(w, 520), h)
    else:
        crop_box = (0, 0, w, h)

    run_ocr = bool(include_ocr and region != "taskbar")

    def _run_npu():
        if region in ("taskbar", "top", "left_sidebar"):
            return _detect_tiled_region(op, img, crop_box)
        obs = op.observe(image=img, active_window=False, diff_only=False, include_ocr=False, include_atspi=False, note=f"see:{region}")
        return list(op.last_elements), float(obs["timings"].get("xdna_yolo_ms", -1.0))

    screen_map = getattr(op, "screen_map", None)
    if run_ocr and region == "full" and isinstance(screen_map, ScreenMap):
        npu_els, ocr_els, times = screen_map.read(img)
        npu_ms, ocr_ms = times["npu_ms"], times["ocr_ms"]
        elements = _merge_npu_and_ocr(npu_els, ocr_els)
        op.ring.record(
            image=img, frame_delta=0.0, note=f"see:full:{screen_map.last_how}",
            elements=[{"id": e.id, "kind": e.kind, "label": e.label, "bbox": list(e.bbox)} for e in elements],
        )
    elif run_ocr:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_npu = pool.submit(_run_npu)
            f_ocr = pool.submit(_detect_ocr_region, op, img, crop_box)
            npu_els, npu_ms = f_npu.result()
            ocr_els, ocr_ms = f_ocr.result()
        elements = _merge_npu_and_ocr(npu_els, ocr_els)
    else:
        npu_els, npu_ms = _run_npu()
        ocr_ms = 0.0
        elements = npu_els

    op.last_elements = elements
    timings = {
        "capture_ms": cap_ms,
        "capture_source": op.capturer.last_source,
        "xdna_npu_ms": npu_ms,
        "ocr_ms": ocr_ms,
    }

    # Publish boxes to live click-through Wayland HUD when Developer Overlay Mode is enabled
    publish_dev_boxes(elements, (w, h), region=region, duration_s=dev_duration_s, force=publish_dev_force)

    cx1, cy1, cx2, cy2 = crop_box
    cropped_rgba = img.crop(crop_box).convert("RGBA")

    # Shrink first and draw afterwards, so that rulers and box numbers stay readable on a 4K monitor
    ruler_top = 26
    ruler_left = 48
    max_w = (1800 if region == "taskbar" else 1280) - ruler_left
    scale = min(1.0, max_w / cropped_rgba.width)
    if scale < 1.0:
        cropped_rgba = cropped_rgba.resize((max_w, max(1, round(cropped_rgba.height * scale))), Image.Resampling.LANCZOS)
    crop_w, crop_h = cx2 - cx1, cy2 - cy1

    def px(v: float) -> int:
        return round(v * scale)

    # Subtle semi-transparent coordinate grid so Qwen4 can trace unboxed search bars directly to X & Y rulers
    grid_layer = Image.new("RGBA", cropped_rgba.size, (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(grid_layer)
    step_x = 100 if region == "taskbar" else 200
    step_y = 60 if region in ("taskbar", "top") else 200
    for gx in range(step_x, crop_w, step_x):
        gdraw.line([(px(gx), 0), (px(gx), cropped_rgba.height)], fill=(0, 220, 255, 42), width=1)
    for gy in range(step_y, crop_h, step_y):
        gdraw.line([(0, px(gy)), (cropped_rgba.width, px(gy))], fill=(255, 200, 60, 42), width=1)
    annot = Image.alpha_composite(cropped_rgba, grid_layer).convert("RGB")

    draw = ImageDraw.Draw(annot)
    for el in elements:
        x1, y1, x2, y2 = px(el.bbox[0] - cx1), px(el.bbox[1] - cy1), px(el.bbox[2] - cx1), px(el.bbox[3] - cy1)
        lcx, lcy = px(el.cx - cx1), px(el.cy - cy1)
        is_text = el.kind == "text"
        box_color = (45, 235, 115) if is_text else (0, 240, 255)
        tag_color = (140, 255, 170) if is_text else (255, 255, 0)
        draw.rectangle([x1, y1, x2, y2], outline=box_color, width=1 if is_text else 2)
        draw.ellipse([lcx - 3, lcy - 3, lcx + 3, lcy + 3], fill=(255, 40, 40), outline=(255, 255, 255), width=1)
        tag = str(el.id)
        bw = 6 + 6 * len(tag)
        by = max(0, y1 - 13)
        draw.rectangle([x1, by, x1 + bw, by + 12], fill=(0, 0, 0))
        draw.text((x1 + 3, by + 1), tag, fill=tag_color)

    # Add BOTH top X pixel ruler AND left Y pixel ruler, labelled in full-screen physical pixels
    canvas = Image.new("RGB", (annot.width + ruler_left, annot.height + ruler_top), (12, 14, 20))
    canvas.paste(annot, (ruler_left, ruler_top))
    rdraw = ImageDraw.Draw(canvas)
    for x in range(0, crop_w, step_x):
        rdraw.line([(ruler_left + px(x), 0), (ruler_left + px(x), ruler_top)], fill=(0, 220, 255), width=1)
        rdraw.text((ruler_left + px(x) + 3, 6), str(cx1 + x), fill=(240, 248, 255))
    for y in range(0, crop_h, step_y):
        rdraw.line([(0, ruler_top + px(y)), (ruler_left, ruler_top + px(y))], fill=(255, 195, 55), width=1)
        rdraw.text((4, ruler_top + px(y) + 2), str(cy1 + y), fill=(255, 224, 130))

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=88)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    lines = [el.to_compact_line() for el in elements]
    summary = (
        f"Annotated {region} image (full_screen={w}x{h}, crop=({cx1},{cy1},{cx2},{cy2}), "
        f"timings={timings}). Cyan=NPU icon, Green=OCR text/input, Red dot=exact click center.\n"
        f"Detected boxes in this region ({len(lines)}):\n" + ("\n".join(lines) or "(none)")
    )
    return summary, b64


def _render_zoom_image(op: ThreeSpeedOperator, center_x: int, center_y: int, size: int = 640) -> tuple[str, str]:
    """2-stage precision zoom: crop a size x size region around (center_x, center_y),
    run 4x-res XDNA 2 NPU OmniParser on it, and draw numbered boxes + X & Y pixel rulers.
    """
    from waypilot.xdna_vision_client import ScreenElement

    img, cap_ms = _capture_clean_frame(op)
    op.input.frame = op.capturer.last_frame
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
    npu_els: list[ScreenElement] = []
    npu_ms = -1.0
    if det is not None and op.parser.npu_detector_connected:
        is_omni = det.model_path is not None and "omniparser" in det.model_path.name.lower()
        labels = ["ui_icon", "unused"] if is_omni else None
        dets, ms = det.detect(tile, score_threshold=0.22 if is_omni else 0.30, labels=labels)
        npu_ms = round(ms, 2)
        for d in dets:
            bx1, by1, bx2, by2 = d["bbox"]
            ax1, ay1, ax2, ay2 = bx1 + x0, by1 + y0, bx2 + x0, by2 + y0
            npu_els.append(ScreenElement(
                id=0, kind="object", label=d["label"],
                cx=(ax1 + ax2) // 2, cy=(ay1 + ay2) // 2,
                bbox=(ax1, ay1, ax2, ay2), score=d["score"],
            ))
    ocr_els, ocr_ms = _detect_ocr_region(op, img, (x0, y0, x1, y1))
    elements = _merge_npu_and_ocr(npu_els, ocr_els)
    op.last_elements = elements
    publish_dev_boxes(elements, (w, h), region="zoom", duration_s=15.0)

    annot = tile.copy()
    draw = ImageDraw.Draw(annot)
    for el in elements:
        lx1, ly1, lx2, ly2 = el.bbox[0] - x0, el.bbox[1] - y0, el.bbox[2] - x0, el.bbox[3] - y0
        lcx, lcy = el.cx - x0, el.cy - y0
        is_text = el.kind == "text"
        draw.rectangle([lx1, ly1, lx2, ly2], outline=(45, 235, 115) if is_text else (0, 240, 255), width=2)
        draw.ellipse([lcx - 4, lcy - 4, lcx + 4, lcy + 4], fill=(255, 40, 40), outline=(255, 255, 255), width=1)
        tag = str(el.id)
        bw = 10 + 7 * len(tag)
        by = max(0, ly1 - 20)
        draw.rectangle([lx1, by, lx1 + bw, by + 18], fill=(0, 0, 0))
        draw.text((lx1 + 3, by + 3), tag, fill=(140, 255, 170) if is_text else (255, 255, 0))

    # Add top X ruler + left Y ruler in exact full-screen physical pixels
    ruler_top = 24
    ruler_left = 48
    canvas = Image.new("RGB", (annot.width + ruler_left, annot.height + ruler_top), (12, 14, 20))
    canvas.paste(annot, (ruler_left, ruler_top))
    rdraw = ImageDraw.Draw(canvas)
    for dx in range(0, annot.width, 80):
        rdraw.line([(ruler_left + dx, 0), (ruler_left + dx, ruler_top)], fill=(0, 220, 255), width=1)
        rdraw.text((ruler_left + dx + 3, 5), str(x0 + dx), fill=(255, 255, 255))
    for dy in range(0, annot.height, 80):
        rdraw.line([(0, ruler_top + dy), (ruler_left, ruler_top + dy)], fill=(255, 195, 55), width=1)
        rdraw.text((4, ruler_top + dy + 3), str(y0 + dy), fill=(255, 224, 130))

    buf = io.BytesIO()
    canvas.save(buf, format="JPEG", quality=90)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    lines = [el.to_compact_line() for el in elements]
    summary = (
        f"Zoomed {size}x{size} region crop=({x0},{y0},{x1},{y1}) on {w}x{h} screen "
        f"(capture={cap_ms}ms, npu_zoom={npu_ms}ms, ocr={ocr_ms}ms).\n"
        f"High-res boxes ({len(lines)} — IDs map directly to full-screen coords):\n"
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

    print(f"[Agent] model={args.model} dry_run={op.input.dry_run} optB_npu={op.parser.npu_detector_connected} optA_flm={flm.is_online()}")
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
                    "max_tokens": 1536,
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
                    publish_toast(final_txt.splitlines()[0][:300], level="ok", duration_s=8.0)
                break

            print(f"[Turn {turn} | {llm_ms} ms] {len(tool_calls)} tool call(s):")
            pending_images: list[tuple[str, str]] = []
            for tc in tool_calls:
                fn = tc["function"]["name"]
                raw_args = tc["function"].get("arguments") or "{}"
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                print(f"  -> {fn}({parsed_args})")
                publish_toast(step_text(fn, parsed_args), duration_s=30.0, dry_run=op.input.dry_run)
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
