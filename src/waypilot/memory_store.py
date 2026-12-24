"""Persistent personal memory (~/.config/waypilot/memory.json), recent files, and clipboard read."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from waypilot.config import CONFIG_DIR, DEFAULT_PROJECT_ROOT
from waypilot.desktop_ops import get_clipboard

MEMORY_PATH = CONFIG_DIR / "memory.json"

DEFAULT_MEMORY: dict[str, str] = {
    "waypilot_repo": str(DEFAULT_PROJECT_ROOT),
}

FOLDER_ALIASES: dict[str, Path] = {
    "downloads": Path.home() / "Downloads",
    "desktop": Path.home() / "Desktop",
    "documents": Path.home() / "Documents",
    "projects": Path.home() / "Projects",
    "pictures": Path.home() / "Pictures",
    "screenshots": Path.home() / "Pictures" / "Screenshots",
    "videos": Path.home() / "Videos",
    "music": Path.home() / "Music",
    "home": Path.home(),
    "waypilot": DEFAULT_PROJECT_ROOT,
}


def _normalize_key(key: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_.-]+", "_", key.strip().lower()).strip("_")
    return clean[:64]


def _save_memory(data: dict[str, str]) -> None:
    MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = MEMORY_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, MEMORY_PATH)


def load_memory() -> dict[str, str]:
    if not MEMORY_PATH.is_file():
        _save_memory(dict(DEFAULT_MEMORY))
        return dict(DEFAULT_MEMORY)
    try:
        raw = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items()}
    except Exception:
        pass
    return {}


def remember_fact(key: str, value: str) -> dict[str, Any]:
    k = _normalize_key(key)
    v = str(value).strip()
    if not k or not v:
        return {"ok": False, "error": "key and value must be non-empty"}
    data = load_memory()
    data[k] = v[:500]
    _save_memory(data)
    return {"ok": True, "remembered": {k: data[k]}, "total_facts": len(data)}


def forget_fact(key: str) -> dict[str, Any]:
    data = load_memory()
    k = _normalize_key(key)
    if k in data:
        removed = data.pop(k)
        _save_memory(data)
        return {"ok": True, "forgot": k, "previous_value": removed, "total_facts": len(data)}
    # Fallback case-insensitive match
    for existing in list(data.keys()):
        if existing.lower() == key.strip().lower():
            removed = data.pop(existing)
            _save_memory(data)
            return {"ok": True, "forgot": existing, "previous_value": removed, "total_facts": len(data)}
    return {"ok": False, "error": f"No saved memory entry for {key!r}", "available_keys": sorted(data.keys())}


def format_memory_context(max_items: int = 20) -> str:
    """Compact one-line summary for auto-injection alongside [Desktop Context]."""
    data = load_memory()
    if not data:
        return ""
    items = [f"{k}={v}" for k, v in list(data.items())[:max_items]]
    return f"[User Memory] {'; '.join(items)}"


def _human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024  # type: ignore[assignment]
    return f"{n} B"


def _human_age(mtime: float, now: float) -> str:
    sec = max(0.0, now - mtime)
    if sec < 60:
        return f"{int(sec)}s ago"
    if sec < 3600:
        return f"{int(sec // 60)}m ago"
    if sec < 86400:
        return f"{sec / 3600:.1f}h ago"
    return f"{sec / 86400:.1f}d ago"


def find_recent_files(folder: str = "Downloads", pattern: str = "*", limit: int = 10) -> dict[str, Any]:
    """List recently modified files in a friendly folder or explicit path."""
    raw_folder = (folder or "Downloads").strip()
    target = FOLDER_ALIASES.get(raw_folder.lower())
    if target is None:
        target = Path(os.path.expanduser(raw_folder))
        if not target.is_absolute():
            target = Path.home() / target

    if not target.is_dir():
        return {
            "ok": False,
            "error": f"Folder does not exist: {target}",
            "known_folders": sorted(FOLDER_ALIASES.keys()),
        }

    pat = (pattern or "*").strip() or "*"
    include_hidden = pat.startswith(".")
    limit = max(1, min(50, int(limit)))

    entries: list[tuple[float, Path]] = []
    try:
        for p in target.glob(pat):
            if not include_hidden and p.name.startswith("."):
                continue
            try:
                st = p.stat()
                entries.append((st.st_mtime, p))
            except OSError:
                continue
    except Exception as ex:
        return {"ok": False, "error": f"Failed scanning {target}: {ex}"}

    entries.sort(key=lambda t: t[0], reverse=True)
    now = time.time()
    out: list[dict[str, Any]] = []
    for mtime, p in entries[:limit]:
        try:
            st = p.stat()
            out.append({
                "name": p.name,
                "path": str(p),
                "is_dir": p.is_dir(),
                "size": _human_size(st.st_size) if p.is_file() else "dir",
                "modified": _human_age(mtime, now),
            })
        except OSError:
            continue

    return {
        "ok": True,
        "folder": str(target),
        "pattern": pat,
        "count": len(out),
        "files": out,
    }


def read_clipboard(max_chars: int = 4000) -> dict[str, Any]:
    """Read current KDE / Wayland clipboard text safely."""
    text = get_clipboard()
    cap = max(100, min(16000, int(max_chars)))
    return {
        "ok": True,
        "chars": len(text),
        "truncated": len(text) > cap,
        "text": text[:cap],
    }
