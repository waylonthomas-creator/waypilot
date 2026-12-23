#!/usr/bin/env python3
"""Fast AT-SPI2 desktop accessibility tree extractor (Layer 0, ~3-15 ms).

Runs on system Python (/usr/bin/python3, which has gi.repository.Atspi) and
prints compact JSON of visible interactive widgets on the active desktop.
"""
from __future__ import annotations

import json
import sys
import time
from typing import Any

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi  # noqa: E402

INTERACTIVE_ROLES = {
    "push button", "toggle button", "check box", "radio button",
    "menu item", "menu", "page tab", "text", "entry", "password text",
    "combo box", "link", "list item", "tree item", "spin button",
    "slider", "tool bar", "icon",
}


def collect_elements(max_elements: int = 80, max_depth: int = 7, budget_ms: float = 40.0) -> dict[str, Any]:
    t0 = time.perf_counter()
    deadline = t0 + (budget_ms / 1000.0)
    desktop = Atspi.get_desktop(0)
    results: list[dict[str, Any]] = []
    apps_seen: list[str] = []

    def walk(node, app_name: str, depth: int) -> None:
        if len(results) >= max_elements or depth > max_depth or time.perf_counter() > deadline:
            return
        try:
            role = node.get_role_name() or ""
            name = (node.get_name() or "").strip()
            if role in INTERACTIVE_ROLES and name:
                comp = node.get_component_iface()
                if comp is not None:
                    ext = comp.get_extents(Atspi.CoordType.SCREEN)
                    if ext.width > 2 and ext.height > 2 and ext.x >= 0 and ext.y >= 0:
                        x1, y1 = int(ext.x), int(ext.y)
                        x2, y2 = int(ext.x + ext.width), int(ext.y + ext.height)
                        results.append({
                            "app": app_name,
                            "role": role,
                            "label": name[:80],
                            "cx": (x1 + x2) // 2,
                            "cy": (y1 + y2) // 2,
                            "bbox": [x1, y1, x2, y2],
                        })
            child_count = min(node.get_child_count(), 60)
            for idx in range(child_count):
                if len(results) >= max_elements or time.perf_counter() > deadline:
                    return
                child = node.get_child_at_index(idx)
                if child is not None:
                    walk(child, app_name, depth + 1)
        except Exception:
            return

    n_apps = desktop.get_child_count()
    for i in range(n_apps):
        if time.perf_counter() > deadline or len(results) >= max_elements:
            break
        try:
            app = desktop.get_child_at_index(i)
            if app is None:
                continue
            app_name = app.get_name() or "unknown"
            apps_seen.append(app_name)
            walk(app, app_name, 0)
        except Exception:
            continue

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return {"atspi_ms": elapsed_ms, "apps": apps_seen, "elements": results}


if __name__ == "__main__":
    print(json.dumps(collect_elements()))
