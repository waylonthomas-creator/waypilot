"""3-Speed Desktop & Game Control Engine:
  - Speed 1 (Reflex, 5-50 ms): Compiled-once procedures, NPU YOLO + OCR, freeze/soft-lock checks
  - Speed 2 (Interactive, 200-700 ms): Incremental element diffs for warm Qwen4 Loom KV cache
  - Speed 3 (Reasoning, 1-10 s): Rolling 45s debug ring buffer + on-demand crop inspection
"""
from __future__ import annotations

import base64
import io
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

from waypilot import click_target
from waypilot.capture import ScreenCapturer, compute_frame_delta
from waypilot.config import load_config
from waypilot.desktop_ops import wrong_window
from waypilot.input_ctrl import InputController
from waypilot.ring_buffer import DebugRingBuffer
from waypilot.xdna_vision_client import FastScreenParser, ScreenElement

ATSPI_HELPER = Path(__file__).resolve().parent / "atspi_helper.py"


REFLEX_STEP_FIELDS = {
    "wait_ms": ("ms",),
    "hold_key": ("key",),
    "click_label": ("contains",),
    "click_xy": ("x", "y"),
    "move_rel": ("dx", "dy"),
    "type": ("text",),
}


def check_reflex_steps(steps: list[Any]) -> str | None:
    """Describe the first invalid step, or return None. Checked before anything runs."""
    for i, step in enumerate(steps, start=1):
        op = step.get("op") if isinstance(step, dict) else None
        if op not in REFLEX_STEP_FIELDS:
            valid = "; ".join(f"{k}({', '.join(v)})" for k, v in REFLEX_STEP_FIELDS.items())
            return f"Step {i} has unknown op {op!r}. Nothing was run. Valid ops and required fields: {valid}"
        missing = [f for f in REFLEX_STEP_FIELDS[op] if f not in step]
        if missing:
            return f"Step {i} ({op}) lacks {', '.join(missing)}. Nothing was run."
    return None


def query_atspi_elements() -> tuple[list[dict[str, Any]], float]:
    """Query KDE/Linux AT-SPI2 tree via system python3 (Layer 0, ~3-20 ms)."""
    if not ATSPI_HELPER.is_file():
        return [], 0.0
    try:
        proc = subprocess.run(
            ["/usr/bin/python3", str(ATSPI_HELPER)],
            capture_output=True, text=True, timeout=0.5,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            return data.get("elements", []), float(data.get("atspi_ms", 0.0))
    except Exception:
        pass
    return [], 0.0


def changed_around(before: Image.Image, after: Image.Image, at: tuple[int, int]) -> bool:
    """Whether something changed near a click, apart from the mouse pointer itself."""
    if before.size != after.size:
        return True
    x, y = at
    box = (max(0, x - 400), max(0, y - 300), min(before.width, x + 400), min(before.height, y + 300))
    if box[2] <= box[0] or box[3] <= box[1]:
        return False
    a, b = (np.asarray(i.crop(box).convert("L"), dtype=np.int16) for i in (before, after))
    changed = np.abs(a - b) > 25
    left, top = x - box[0], y - box[1]
    changed[max(0, top - 16):top + 64, max(0, left - 16):left + 64] = False  # the pointer
    return int(changed.sum()) >= 60


class ScreenDiffTracker:
    """Computes compact incremental screen deltas to minimize LLM prefill tokens."""

    def __init__(self) -> None:
        self._prev_sig: dict[str, tuple[int, int]] = {}

    def format_diff(self, elements: list[ScreenElement]) -> tuple[str, dict[str, int]]:
        curr_sig = {f"{e.kind}:{e.label}": (e.cx, e.cy) for e in elements}
        added = [e for e in elements if f"{e.kind}:{e.label}" not in self._prev_sig]
        moved = [
            e for e in elements
            if f"{e.kind}:{e.label}" in self._prev_sig
            and (
                abs(e.cx - self._prev_sig[f"{e.kind}:{e.label}"][0]) > 15
                or abs(e.cy - self._prev_sig[f"{e.kind}:{e.label}"][1]) > 15
            )
        ]
        removed = [k for k in self._prev_sig if k not in curr_sig]
        self._prev_sig = curr_sig

        lines: list[str] = []
        if added:
            lines.append("ADDED:")
            lines.extend("  " + e.to_compact_line() for e in added)
        if moved:
            lines.append("MOVED:")
            lines.extend("  " + e.to_compact_line() for e in moved)
        if removed:
            lines.append("REMOVED: " + ", ".join(removed[:20]))
        if not lines:
            lines.append("NO_ELEMENT_CHANGES")
        return "\n".join(lines), {"added": len(added), "moved": len(moved), "removed": len(removed)}


class ThreeSpeedOperator:
    """Coordinates NPU perception, uinput execution, and rolling debug history."""

    def __init__(
        self,
        zmq_endpoint: str = "tcp://127.0.0.1:5555",
        model_path: str | Path | None = None,
        dry_run: bool = False,
        repro_root: Path | None = None,
    ) -> None:
        self.capturer = ScreenCapturer()
        self.parser = FastScreenParser(zmq_endpoint=zmq_endpoint, model_path=model_path)
        self.input = InputController(dry_run=dry_run)
        self.ring = DebugRingBuffer()
        self.diff = ScreenDiffTracker()
        self.repro_root = repro_root or load_config().paths.repro_dir

        self.last_image: Image.Image | None = None
        self.last_elements: list[ScreenElement] = []
        self.last_timings: dict[str, float] = {}

    def observe(
        self,
        image: Image.Image | None = None,
        active_window: bool = False,
        diff_only: bool = False,
        include_ocr: bool = True,
        include_atspi: bool = True,
        note: str = "",
    ) -> dict[str, Any]:
        cap_ms = 0.0
        if image is None:
            image, cap_ms = self.capturer.capture(active_window=active_window)
            self.input.frame = self.capturer.last_frame

        delta = compute_frame_delta(self.last_image, image)

        # Layer 0 (AT-SPI2) + Layer 1 (XDNA 2 NPU YOLO) + Layer 2 (RapidOCR)
        elements, timings = self._parse_fast(image, include_ocr=include_ocr)
        if include_atspi:
            atspi_els, atspi_ms = query_atspi_elements()
            timings["atspi_ms"] = atspi_ms
            next_id = len(elements) + 1
            for a in atspi_els:
                x1, y1, x2, y2 = a["bbox"]
                elements.append(ScreenElement(
                    id=next_id,
                    kind=f"ui:{a['role']}",
                    label=f"{a['app']}:{a['label']}",
                    cx=a["cx"], cy=a["cy"],
                    bbox=(x1, y1, x2, y2),
                    score=1.0,
                    clickable=False,  # Wayland apps do not know where on the screen they are
                ))
                next_id += 1
        timings["capture_ms"] = cap_ms
        timings["capture_source"] = self.capturer.last_source
        timings["frame_delta"] = round(delta, 4)

        self.last_image = image
        self.last_elements = elements
        self.last_timings = timings

        serialized = [
            {"id": e.id, "kind": e.kind, "label": e.label, "cx": e.cx, "cy": e.cy, "bbox": list(e.bbox), "score": round(e.score, 3)}
            for e in elements
        ]
        self.ring.record(image=image, elements=serialized, frame_delta=delta, note=note)

        if diff_only:
            text_view, counts = self.diff.format_diff(elements)
        else:
            self.diff.format_diff(elements)  # keep baseline synced
            text_view = "\n".join(e.to_compact_line() for e in elements) or "(no elements detected)"
            counts = {"total": len(elements)}

        return {
            "screen_size": list(image.size),
            "npu_connected": self.parser.npu_detector_connected,
            "timings": timings,
            "counts": counts,
            "text": text_view,
            "elements": serialized,
        }

    def _parse_fast(self, image: Image.Image, include_ocr: bool = True) -> tuple[list[ScreenElement], dict[str, float]]:
        if include_ocr:
            return self.parser.parse(image)
        # Ultra-fast NPU-only reflex mode (no OCR)
        elements: list[ScreenElement] = []
        timings: dict[str, float] = {"ocr_ms": 0.0}
        if self.parser.detector is not None and self.parser.npu_detector_connected:
            is_omni = self.parser.detector.model_path is not None and "omniparser" in self.parser.detector.model_path.name.lower()
            dets, det_ms = self.parser.detector.detect(
                image,
                score_threshold=0.25 if is_omni else 0.35,
                labels=["ui_icon", "unused"] if is_omni else None,
            )
            timings["xdna_yolo_ms"] = round(det_ms, 2)
            for idx, d in enumerate(dets, start=1):
                x1, y1, x2, y2 = d["bbox"]
                elements.append(ScreenElement(
                    id=idx, kind="object", label=d["label"],
                    cx=(x1 + x2) // 2, cy=(y1 + y2) // 2,
                    bbox=(x1, y1, x2, y2), score=d["score"],
                ))
        else:
            timings["xdna_yolo_ms"] = -1.0
        return elements, timings

    def find_element(self, element_id: int) -> ScreenElement:
        for e in self.last_elements:
            if e.id == element_id:
                return e
        raise KeyError(f"Element id={element_id} not in last observation (have {len(self.last_elements)})")

    def click_element(self, element_id: int, button: str = "left", double: bool = False, words: str = "") -> dict[str, Any]:
        """words: click on these words if they are only a part of the element's text."""
        el = self.find_element(element_id)
        if not el.clickable:
            raise ValueError(f"Element [{el.id}] {el.label!r} has no known screen position. Use see_screen and click the box or its coordinates.")
        x, y = click_target.Item(el.label, el.id, (0, 0), el.bbox, tuple(el.letters)).aim(words) or (el.cx, el.cy)
        rec = self.input.click_abs(x, y, button=button, double=double, label=f"[{el.id}] {el.label}")
        self.ring.record(None, [], 0.0, action={"action": rec.action, "params": rec.params, "target": el.label})
        return {"clicked": click_target.visible_text(el) or "the icon", "x": x, "y": y, "dry_run": rec.dry_run}

    def ensure_npu_connected(self) -> None:
        """Reconnect the NPU sidecar if it was started after this process."""
        det = self.parser.detector
        if det is not None and not (self.parser.npu_detector_connected and getattr(det, "is_ready", True)):
            self.parser.npu_detector_connected = self.parser.detector.connect()

    def verify_visual_change(self, before_img: Image.Image | None, at: tuple[int, int] | None = None) -> dict[str, Any]:
        """Quick 3 ms PipeWire check after an action to verify the screen actually reacted."""
        if self.input.dry_run or before_img is None:
            return {}
        time.sleep(0.14)
        after_pw = self.capturer._try_pipewire_shm()
        if after_pw is None:
            return {}
        after_img, _ = after_pw
        delta = round(compute_frame_delta(before_img, after_img), 4)
        if delta < 0.002 and at is not None:
            # A tick or an opened list is too small for that comparison, and slower than the first look.
            time.sleep(0.2)
            later = self.capturer._try_pipewire_shm()
            if later is None or not changed_around(before_img, later[0], at):
                return {"screen_changed": "unclear", "note": "A small change under the pointer cannot be seen this way. Look before you click again: a second click can undo the first."}
            return {"screen_changed": True, "frame_delta": delta}
        return {"screen_changed": delta >= 0.002, "frame_delta": delta}

    def drag(self, x1: int, y1: int, x2: int, y2: int, duration_ms: int = 260) -> dict[str, Any]:
        """Drag from (x1, y1) to (x2, y2) and report whether the screen reacted."""
        before = self.capturer._try_pipewire_shm()
        before_img = before[0] if before else self.last_image
        rec = self.input.drag_abs(x1, y1, x2, y2, duration_ms=duration_ms)
        res = {"action": rec.action, "params": rec.params, "dry_run": rec.dry_run}
        res.update(self.verify_visual_change(before_img))
        return res

    def inspect_crop_b64(self, element_id: int, pad: int = 16) -> dict[str, Any]:
        """Escape hatch: return only a tight base64 PNG crop for VLM inspection."""
        if self.last_image is None:
            raise RuntimeError("No frame captured yet")
        el = self.find_element(element_id)
        w, h = self.last_image.size
        x1, y1, x2, y2 = el.bbox
        crop = self.last_image.crop((max(0, x1 - pad), max(0, y1 - pad), min(w, x2 + pad), min(h, y2 + pad)))
        buf = io.BytesIO()
        crop.save(buf, format="PNG")
        return {
            "element_id": element_id,
            "label": el.label,
            "crop_size": list(crop.size),
            "png_base64": base64.b64encode(buf.getvalue()).decode("ascii"),
        }

    def run_reflex_procedure(self, steps: list[dict[str, Any]], max_iterations: int = 1) -> dict[str, Any]:
        """Execute a compiled-once deterministic action sequence without LLM calls.

        Supported step ops:
          - {"op": "wait_ms", "ms": 200}
          - {"op": "hold_key", "key": "w", "hold_ms": 500, "assert_motion": true}
          - {"op": "click_label", "contains": "PLAY", "include_ocr": true}
          - {"op": "click_xy", "x": 500, "y": 400}
          - {"op": "move_rel", "dx": 120, "dy": 0, "steps": 6}
          - {"op": "type", "text": "hello", "window": "kate"}
        """
        if (problem := check_reflex_steps(steps)) is not None:
            raise ValueError(problem)
        log: list[dict[str, Any]] = []
        t_start = time.perf_counter()
        for it in range(max(1, max_iterations)):
            for idx, step in enumerate(steps):
                op = step.get("op")
                if op == "wait_ms":
                    self.input._sleep(max(0.0, float(step.get("ms", 100)) / 1000.0))
                    log.append({"iter": it, "step": idx, "op": op, "ok": True})
                elif op == "hold_key":
                    rec = self.input.hold_key(str(step["key"]), int(step.get("hold_ms", 100)))
                    entry: dict[str, Any] = {"iter": it, "step": idx, "op": op, "key": step["key"], "ok": True}
                    if step.get("assert_motion"):
                        obs = self.observe(include_ocr=False, note=f"motion_check:{step['key']}")
                        delta = obs["timings"]["frame_delta"]
                        entry["frame_delta"] = delta
                        if delta < float(step.get("min_delta", 0.002)):
                            entry["ok"] = False
                            entry["anomaly"] = "POSSIBLE_SOFTLOCK_OR_FREEZE"
                            bundle = self.ring.dump_repro_bundle(self.repro_root, reason=f"softlock_{step['key']}")
                            entry["repro_bundle"] = str(bundle)
                            log.append(entry)
                            return {"status": "anomaly_stopped", "elapsed_ms": round((time.perf_counter() - t_start) * 1000, 1), "log": log}
                    log.append(entry)
                elif op == "click_label":
                    needle = str(step["contains"]).lower()
                    obs = self.observe(include_ocr=bool(step.get("include_ocr", True)), note=f"find:{needle}")
                    fits = [e for e in self.last_elements if e.clickable and needle in e.label.lower()]
                    exact = [e for e in fits if click_target.key(click_target.visible_text(e)) == click_target.key(needle)]
                    match = next(iter(exact or fits), None)
                    if match is None:
                        log.append({"iter": it, "step": idx, "op": op, "contains": needle, "ok": False, "error": "not_found"})
                        return {"status": "target_not_found", "elapsed_ms": round((time.perf_counter() - t_start) * 1000, 1), "log": log}
                    res = self.click_element(match.id, words=needle)
                    log.append({"iter": it, "step": idx, "op": op, "ok": True, **res})
                elif op == "click_xy":
                    rec = self.input.click_abs(int(step["x"]), int(step["y"]), button=str(step.get("button", "left")))
                    log.append({"iter": it, "step": idx, "op": op, "ok": True, "dry_run": rec.dry_run})
                elif op == "move_rel":
                    rec = self.input.move_rel(int(step["dx"]), int(step["dy"]), steps=int(step.get("steps", 4)))
                    log.append({"iter": it, "step": idx, "op": op, "ok": True, "dry_run": rec.dry_run})
                elif op == "type":
                    if step.get("window") and not self.input.dry_run and (why := wrong_window(str(step["window"]))):
                        raise ValueError(why)
                    rec = self.input.type_text(str(step["text"]))
                    log.append({"iter": it, "step": idx, "op": op, "ok": True, "dry_run": rec.dry_run})
                else:
                    raise ValueError(f"Unsupported reflex op: {op!r}")
        return {"status": "completed", "elapsed_ms": round((time.perf_counter() - t_start) * 1000, 1), "log": log}
