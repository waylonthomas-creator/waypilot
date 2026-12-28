"""Rolling 30-60s visual + input + state debug ring buffer for game & desktop QA."""
from __future__ import annotations

import io
import json
import time
import tempfile
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image


@dataclass
class RingEntry:
    ts: float
    frame_delta: float
    elements: list[dict[str, Any]]
    action: dict[str, Any] | None = None
    note: str = ""
    jpeg_bytes: bytes = field(default=b"", repr=False)


class DebugRingBuffer:
    """Bounded in-memory rolling history of frames, elements, and actions."""

    def __init__(self, max_seconds: float = 45.0, max_entries: int = 180, jpeg_quality: int = 70) -> None:
        self.max_seconds = max_seconds
        self.max_entries = max_entries
        self.jpeg_quality = jpeg_quality
        self._entries: deque[RingEntry] = deque(maxlen=max_entries)

    def record(
        self,
        image: Image.Image | None,
        elements: list[dict[str, Any]],
        frame_delta: float,
        action: dict[str, Any] | None = None,
        note: str = "",
    ) -> None:
        now = time.time()
        jpg = b""
        if image is not None:
            buf = io.BytesIO()
            thumb = image.copy()
            thumb.thumbnail((1280, 720), Image.Resampling.BILINEAR)
            thumb.convert("RGB").save(buf, format="JPEG", quality=self.jpeg_quality)
            jpg = buf.getvalue()
        self._entries.append(
            RingEntry(ts=now, frame_delta=frame_delta, elements=elements, action=action, note=note, jpeg_bytes=jpg)
        )
        cutoff = now - self.max_seconds
        while self._entries and self._entries[0].ts < cutoff:
            self._entries.popleft()

    def recent_summary(self, seconds: float = 15.0) -> list[dict[str, Any]]:
        cutoff = time.time() - seconds
        out: list[dict[str, Any]] = []
        for idx, entry in enumerate(self._entries):
            if entry.ts < cutoff:
                continue
            out.append({
                "index": idx,
                "age_s": round(time.time() - entry.ts, 2),
                "frame_delta": round(entry.frame_delta, 4),
                "element_count": len(entry.elements),
                "action": entry.action,
                "note": entry.note,
                "has_frame": bool(entry.jpeg_bytes),
            })
        return out

    def dump_repro_bundle(self, out_dir: Path, reason: str = "manual") -> Path:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        bundle_dir = Path(tempfile.mkdtemp(prefix=f"repro-{stamp}-", dir=out_dir))
        timeline: list[dict[str, Any]] = []
        for idx, entry in enumerate(self._entries):
            frame_name = None
            if entry.jpeg_bytes:
                frame_name = f"frame_{idx:04d}.jpg"
                (bundle_dir / frame_name).write_bytes(entry.jpeg_bytes)
            timeline.append({
                "index": idx,
                "ts": entry.ts,
                "frame_delta": round(entry.frame_delta, 5),
                "action": entry.action,
                "note": entry.note,
                "frame": frame_name,
                "elements": entry.elements,
            })
        manifest = {
            "reason": reason,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "entry_count": len(timeline),
            "timeline": timeline,
        }
        (bundle_dir / "timeline.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return bundle_dir
