#!/usr/bin/env python3
"""XDNA 2 NPU Vision Client + Fast Screen Parser for Loom / Qwen4 Desktop & Game Control.

Combines:
  1. XdnaZmqDetector: Talks to the Strix Halo XDNA 2 FlexMLRT YOLO sidecar
     (tcp://127.0.0.1:5555) using the frigate-xdna ZMQ binary protocol.
  2. RapidOCR (ONNX): Fast PP-OCR text extraction for menus, HUDs, and desktop labels.
  3. LoomClient: Connects to local Loom / Lemonade OpenAI-compatible endpoints
     (e.g. Qwen4-35B-A3B on Radeon 8060S) with compact indexed screen elements.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import zmq
from PIL import Image, ImageDraw
from rapidocr_onnxruntime import RapidOCR

from waypilot.ocr_lines import read_items


@dataclass
class ScreenElement:
    id: int
    kind: str  # "text" or "object"
    label: str
    cx: int
    cy: int
    bbox: tuple[int, int, int, int]  # x1, y1, x2, y2
    score: float
    clickable: bool = True  # False when the position is not known in screen pixels
    letters: tuple[int, ...] = ()  # x position of each character, for text only

    def to_compact_line(self) -> str:
        if not self.clickable:
            return f'[{self.id}] {self.kind} "{self.label}" (position unknown, not clickable by ID)'
        x1, y1, x2, y2 = self.bbox
        return f'[{self.id}] {self.kind} "{self.label[:80]}" center=({self.cx},{self.cy}) box=({x1},{y1},{x2},{y2}) conf={self.score:.2f}'


def infer_model_input_size(model_path: Path | None, default: tuple[int, int] = (320, 320)) -> tuple[int, int]:
    """Infer square YOLO ONNX input resolution (e.g. 640 or 320) from filename or ONNX metadata."""
    if model_path is None:
        return default
    m = re.search(r"(?:^|[-_])(320|416|512|640|768|960|1024)(?:$|[-_.])", model_path.stem)
    if m:
        sz = int(m.group(1))
        return (sz, sz)
    return default


class XdnaZmqDetector:
    """Client for the XDNA 2 FlexMLRT YOLO ZMQ sidecar (frigate-xdna protocol)."""

    def __init__(
        self,
        endpoint: str = "tcp://127.0.0.1:5555",
        model_path: str | Path | None = None,
        input_size: tuple[int, int] | None = None,
        timeout_ms: int = 2000,
    ) -> None:
        self.endpoint = endpoint
        self.model_path = Path(model_path) if model_path else None
        self.input_size = input_size if input_size is not None else infer_model_input_size(self.model_path)
        self.timeout_ms = timeout_ms
        self._ctx = zmq.Context.instance()
        self._sock: zmq.Socket | None = None
        self._ready = False
        self._lock = threading.RLock()  # a request socket belongs to one thread at a time

    def connect(self) -> bool:
        """Attempt handshake with the XDNA 2 ZMQ sidecar. Returns True if ready."""
        with self._lock:
            return self._connect()

    def _connect(self) -> bool:
        self.close()
        sock = self._ctx.socket(zmq.REQ)
        sock.setsockopt(zmq.LINGER, 0)
        sock.setsockopt(zmq.RCVTIMEO, self.timeout_ms)
        sock.setsockopt(zmq.SNDTIMEO, self.timeout_ms)
        sock.connect(self.endpoint)
        self._sock = sock

        try:
            sock.send_multipart([json.dumps({"model_request": True}).encode()])
            reply = json.loads(sock.recv().decode())
            if isinstance(reply.get("input_shape"), list) and len(reply["input_shape"]) == 4:
                self.input_size = (int(reply["input_shape"][3]), int(reply["input_shape"][2]))
            elif reply.get("width") and reply.get("height"):
                self.input_size = (int(reply["width"]), int(reply["height"]))
            elif isinstance(reply.get("model_name"), str):
                inferred = infer_model_input_size(Path(reply["model_name"]), default=self.input_size)
                self.input_size = inferred
            if reply.get("model_loaded"):
                self._ready = True
                return True

            if self.model_path and self.model_path.is_file():
                onnx_bytes = self.model_path.read_bytes()
                header = json.dumps({
                    "model_data": True,
                    "model_name": self.model_path.name,
                }).encode()
                sock.send_multipart([header, onnx_bytes])
                reply2 = json.loads(sock.recv().decode())
                self._ready = bool(reply2.get("model_loaded"))
                return self._ready
        except zmq.ZMQError:
            self.close()
            return False
        return False

    @property
    def is_ready(self) -> bool:
        return self._ready

    def detect(
        self,
        image: Image.Image,
        score_threshold: float = 0.35,
        labels: list[str] | None = None,
    ) -> tuple[list[dict[str, Any]], float]:
        """Detect, reconnecting once if the sidecar stalled.

        A request socket that timed out refuses all further requests, so it must be replaced.
        """
        with self._lock:
            try:
                return self._detect_once(image, score_threshold, labels)
            except zmq.ZMQError:
                if self.connect():
                    try:
                        return self._detect_once(image, score_threshold, labels)
                    except zmq.ZMQError:
                        pass
                self.close()  # callers carry on with OCR only
                return [], 0.0

    def _detect_once(
        self,
        image: Image.Image,
        score_threshold: float,
        labels: list[str] | None,
    ) -> tuple[list[dict[str, Any]], float]:
        """Run YOLO inference on the XDNA 2 NPU sidecar. Returns (detections, ms)."""
        if not self._ready or self._sock is None:
            return [], 0.0

        orig_w, orig_h = image.size
        in_w, in_h = self.input_size
        resized = image.convert("RGB").resize((in_w, in_h), Image.Resampling.BILINEAR)
        arr = np.asarray(resized, dtype=np.float32) / 255.0
        # NCHW float32
        tensor = np.ascontiguousarray(np.transpose(arr, (2, 0, 1))[None, ...])

        header = json.dumps({
            "shape": list(tensor.shape),
            "dtype": "float32",
        }).encode()

        t0 = time.perf_counter()
        self._sock.send_multipart([header, tensor.tobytes()])
        raw = self._sock.recv()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        out = np.frombuffer(raw, dtype=np.float32).reshape(-1, 6)
        dets: list[dict[str, Any]] = []
        for row in out:
            cls_id, score, ymin, xmin, ymax, xmax = row.tolist()
            if score < score_threshold:
                continue
            cls_idx = int(cls_id)
            label = labels[cls_idx] if labels and 0 <= cls_idx < len(labels) else f"class_{cls_idx}"
            x1, y1 = int(xmin * orig_w), int(ymin * orig_h)
            x2, y2 = int(xmax * orig_w), int(ymax * orig_h)
            dets.append({
                "label": label,
                "score": float(score),
                "bbox": (x1, y1, x2, y2),
            })
        return dets, elapsed_ms

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close(linger=0)
            self._sock = None
        self._ready = False


class FastScreenParser:
    """Combines XDNA 2 YOLO object/icon detection + RapidOCR into compact Set-of-Marks."""

    def __init__(
        self,
        zmq_endpoint: str | None = "tcp://127.0.0.1:5555",
        model_path: str | Path | None = None,
    ) -> None:
        self.ocr = RapidOCR(use_cls=False, intra_op_num_threads=8)
        self.detector = XdnaZmqDetector(endpoint=zmq_endpoint, model_path=model_path) if zmq_endpoint else None
        self.npu_detector_connected = False
        if self.detector is not None:
            self.npu_detector_connected = self.detector.connect()

    def parse(self, image: Image.Image) -> tuple[list[ScreenElement], dict[str, float]]:
        elements: list[ScreenElement] = []
        timings: dict[str, float] = {}
        next_id = 1

        # 1. XDNA 2 NPU YOLO / OmniParser detection (if sidecar is running)
        if self.detector is not None and self.npu_detector_connected:
            is_omni = self.detector.model_path is not None and "omniparser" in self.detector.model_path.name.lower()
            labels = ["ui_icon", "unused"] if is_omni else None
            thresh = 0.25 if is_omni else 0.35
            dets, det_ms = self.detector.detect(image, score_threshold=thresh, labels=labels)
            timings["xdna_yolo_ms"] = round(det_ms, 2)
            for d in dets:
                x1, y1, x2, y2 = d["bbox"]
                elements.append(ScreenElement(
                    id=next_id,
                    kind="object",
                    label=d["label"],
                    cx=(x1 + x2) // 2,
                    cy=(y1 + y2) // 2,
                    bbox=(x1, y1, x2, y2),
                    score=d["score"],
                ))
                next_id += 1
        else:
            timings["xdna_yolo_ms"] = -1.0

        # 2. Fast PP-OCR text extraction (downscale >1920px frames and rescale coords back)
        t0 = time.perf_counter()
        orig_w, orig_h = image.size
        max_w = 1920
        if orig_w > max_w:
            scale = max_w / orig_w
            ocr_img = image.convert("RGB").resize((max_w, int(orig_h * scale)), Image.Resampling.BILINEAR)
            inv = 1.0 / scale
        else:
            ocr_img = image.convert("RGB")
            inv = 1.0
        items = read_items(self.ocr, np.asarray(ocr_img), inv)
        timings["ocr_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)

        for item in items:
            x1, y1, x2, y2 = item.bbox
            elements.append(ScreenElement(
                id=next_id,
                kind="text",
                label=item.text,
                cx=(x1 + x2) // 2,
                cy=(y1 + y2) // 2,
                bbox=item.bbox,
                score=item.score,
                letters=item.letters,
            ))
            next_id += 1

        return elements, timings


def probe_loom_endpoints() -> list[dict[str, Any]]:
    """Discover local Loom / Lemonade OpenAI-compatible servers."""
    candidates = [
        ("loom-gpu", "http://127.0.0.1:8002/v1/models"),
        ("loom-npu", "http://127.0.0.1:8003/v1/models"),
        ("lemonade", "http://127.0.0.1:13305/api/v1/models"),
    ]
    found: list[dict[str, Any]] = []
    with httpx.Client(timeout=2.0) as client:
        for name, url in candidates:
            try:
                resp = client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    models = [m.get("id") for m in data.get("data", [])]
                    found.append({"name": name, "url": url, "models": models})
            except Exception:
                pass
    return found


def make_synthetic_ui_frame() -> Image.Image:
    """Create a synthetic desktop/game menu frame for self-testing."""
    img = Image.new("RGB", (960, 540), color=(24, 28, 36))
    draw = ImageDraw.Draw(img)

    buttons = [
        ((80, 90, 320, 150), (46, 125, 50), "PLAY GAME"),
        ((80, 180, 320, 240), (55, 71, 79), "VIDEO SETTINGS"),
        ((80, 270, 320, 330), (55, 71, 79), "KEYBINDS"),
        ((80, 360, 320, 420), (140, 40, 40), "QUIT TO DESKTOP"),
        ((640, 40, 900, 90), (35, 45, 60), "FPS: 120  HP: 100"),
    ]
    for (x1, y1, x2, y2), fill, label in buttons:
        draw.rectangle([x1, y1, x2, y2], fill=fill, outline=(200, 210, 220), width=2)
        draw.text((x1 + 20, y1 + 20), label, fill=(255, 255, 255))
    return img


def main() -> None:
    ap = argparse.ArgumentParser(description="XDNA 2 Vision + Loom Client")
    ap.add_argument("--self-test", action="store_true", help="Run synthetic UI parse + Loom discovery test")
    ap.add_argument("--image", type=Path, help="Parse a real screenshot PNG/JPG")
    ap.add_argument("--zmq", default=os.environ.get("XDNA_ZMQ", "tcp://127.0.0.1:5555"))
    ap.add_argument("--model", type=Path, default=None, help="Optional local YOLO ONNX for ZMQ handshake")
    args = ap.parse_args()

    parser = FastScreenParser(zmq_endpoint=args.zmq, model_path=args.model)
    print(f"XDNA 2 ZMQ YOLO sidecar ({args.zmq}): {'CONNECTED' if parser.npu_detector_connected else 'NOT RUNNING (OCR-only fallback)'}")

    endpoints = probe_loom_endpoints()
    print("Active Loom / Lemonade endpoints:")
    for ep in endpoints:
        print(f"  - {ep['name']}: {ep['url']} -> {ep['models']}")
    if not endpoints:
        print("  (none detected on :8002, :8003, :13305)")

    if args.self_test or args.image:
        img = Image.open(args.image) if args.image else make_synthetic_ui_frame()
        # Warmup + measured run
        _, _ = parser.parse(img)
        elements, timings = parser.parse(img)
        print(f"\nParsed {len(elements)} screen elements | timings={timings}")
        for el in elements:
            print(" ", el.to_compact_line())


if __name__ == "__main__":
    main()
