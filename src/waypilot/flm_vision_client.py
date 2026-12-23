#!/usr/bin/env python3
"""Option A Client: FastFlowLM Vision-Language Model running on AMD XDNA 2 NPU.

Talks to `flm serve` (OpenAI-compatible /v1/chat/completions on http://127.0.0.1:52625/v1)
so Qwen4-35B-A3B on Loom can offload visual analysis, UI glitch triage, and OCR to the NPU
with 0% Radeon 8060S GPU load.
"""
from __future__ import annotations

import argparse
import base64
import io
import os
import time
from pathlib import Path
from typing import Any

import httpx
from PIL import Image


class FlmVisionClient:
    """OpenAI-compatible client for FastFlowLM NPU VLM server."""

    def __init__(self, base_url: str | None = None, model: str | None = None, timeout_s: float = 60.0) -> None:
        self.base_url = (base_url or os.environ.get("FLM_URL", "http://127.0.0.1:52625/v1")).rstrip("/")
        self.model = model or os.environ.get("FLM_MODEL")
        self.timeout_s = timeout_s

    def active_model(self) -> str:
        if self.model:
            return self.model
        state_file = Path.home() / ".cache" / "flm-serve" / "flm.model"
        if state_file.is_file():
            val = state_file.read_text(encoding="utf-8").strip()
            if val:
                return val
        return "minicpm-v-4.7:1b"

    def list_models(self) -> list[str]:
        try:
            with httpx.Client(timeout=3.0) as client:
                r = client.get(f"{self.base_url}/models")
                if r.status_code == 200:
                    return [m["id"] for m in r.json().get("data", []) if "id" in m]
        except Exception:
            pass
        return []

    def is_online(self) -> bool:
        return bool(self.list_models())

    def analyze_image(
        self,
        image: Image.Image,
        prompt: str,
        max_tokens: int = 256,
        max_side: int = 1024,
        temperature: float = 0.1,
    ) -> dict[str, Any]:
        model_id = self.active_model()

        img = image.convert("RGB")
        if max(img.size) > max_side:
            img = img.copy()
            img.thumbnail((max_side, max_side), Image.Resampling.BILINEAR)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")

        payload = {
            "model": model_id,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
        }

        t0 = time.perf_counter()
        with httpx.Client(timeout=self.timeout_s) as client:
            r = client.post(f"{self.base_url}/chat/completions", json=payload)
            r.raise_for_status()
            data = r.json()
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        text = data["choices"][0]["message"]["content"]
        usage = data.get("usage", {})
        return {
            "model": model_id,
            "elapsed_ms": elapsed_ms,
            "image_sent_size": list(img.size),
            "usage": usage,
            "answer": text,
        }


def main() -> None:
    ap = argparse.ArgumentParser(description="Test Option A: FastFlowLM NPU VLM")
    ap.add_argument("--image", type=Path, help="Image path (omit to use synthetic game menu)")
    ap.add_argument("--prompt", default="List all buttons and HUD stats visible in this image briefly.")
    ap.add_argument("--url", default=None)
    args = ap.parse_args()

    from waypilot.xdna_vision_client import make_synthetic_ui_frame

    client = FlmVisionClient(base_url=args.url)
    models = client.list_models()
    print(f"FLM online={bool(models)} models={models}")
    if not models:
        raise SystemExit("FastFlowLM server not reachable. Start it with: ./scripts/npu_mode.sh option-a")

    img = Image.open(args.image) if args.image else make_synthetic_ui_frame()
    res = client.analyze_image(img, args.prompt)
    print(f"\n[FLM NPU] model={res['model']} elapsed={res['elapsed_ms']} ms size={res['image_sent_size']} usage={res['usage']}")
    print(res["answer"])


if __name__ == "__main__":
    main()
