"""OS-native fast desktop actions for KDE Plasma 6 Wayland (5-50 ms reflex tier).

Avoids hunting for icons when the OS can do it directly:
  - launch_app(name): fuzzy-matches .desktop entries and runs gtk-launch / kioclient
  - open_url(url): opens URLs/files directly via xdg-open
  - set_clipboard(text) / get_clipboard(): native KDE Klipper via qdbus6
  - list_windows() / focus_window(query): KDE KWin Plasma 6 scripting DBus
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from waypilot.config import live_execution_allowed

APP_ALIASES: dict[str, list[str]] = {
    "chrome": ["google-chrome", "com.google.Chrome", "chromium"],
    "google chrome": ["google-chrome", "com.google.Chrome"],
    "browser": ["google-chrome", "firefox"],
    "firefox": ["firefox"],
    "files": ["org.kde.dolphin", "dolphin"],
    "file manager": ["org.kde.dolphin", "dolphin"],
    "dolphin": ["org.kde.dolphin", "dolphin"],
    "terminal": ["org.kde.konsole", "konsole", "kitty", "alacritty"],
    "konsole": ["org.kde.konsole", "konsole"],
    "settings": ["systemsettings", "kdesystemsettings"],
    "system settings": ["systemsettings", "kdesystemsettings"],
    "lemonade": ["lemonade-app", "lemonade-web-app"],
    "steam": ["steam"],
    "code": ["code", "code-oss", "vscodium"],
    "vscode": ["code", "code-oss"],
    "antigravity": ["antigravity"],
}

DESKTOP_DIRS = [
    Path.home() / ".local" / "share" / "applications",
    Path("/usr/local/share/applications"),
    Path("/usr/share/applications"),
]


def _scan_desktop_entries() -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    seen: set[str] = set()
    for d in DESKTOP_DIRS:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.desktop")):
            stem = p.stem
            if stem in seen:
                continue
            seen.add(stem)
            name = stem
            try:
                for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
                    if line.startswith("Name="):
                        name = line.split("=", 1)[1].strip()
                        break
            except OSError:
                pass
            entries.append({"id": stem, "name": name, "path": str(p)})
    return entries


def launch_app(query: str) -> dict[str, Any]:
    """Launch a desktop application by friendly name or .desktop ID (~15 ms).

    When ``[browser] auto_cdp_on_launch = true`` and launching Chrome, launches
    (or focuses) the CDP-enabled Chrome window on port 9222 so DOM tab/form
    control works seamlessly on websites like Amazon, Gmail, and YouTube.
    """
    q = query.strip().lower()
    if not q:
        return {"ok": False, "error": "empty app query"}
    if not live_execution_allowed():
        return {"ok": True, "dry_run": True, "would_launch": query}

    if q in ("chrome", "google chrome", "google-chrome", "browser"):
        try:
            from waypilot.browser_cdp import is_cdp_available, launch_chrome_with_cdp
            from waypilot.config import load_config

            cfg = load_config()
            if cfg.browser.auto_cdp_on_launch:
                if is_cdp_available(cfg.browser.cdp_url):
                    focus_window("chrome")
                    return {
                        "ok": True,
                        "launched": "Google Chrome (CDP active)",
                        "cdp_available": True,
                        "cdp_url": cfg.browser.cdp_url,
                    }
                port = 9222
                m = re.search(r":(\d+)", cfg.browser.cdp_url)
                if m:
                    port = int(m.group(1))
                res = launch_chrome_with_cdp(port=port)
                if res.get("ok"):
                    return {**res, "cdp_available": True}
        except Exception:
            pass

    entries = _scan_desktop_entries()
    by_id = {e["id"].lower(): e for e in entries}

    chosen: dict[str, str] | None = None
    # 1. Alias match
    for alias, candidates in APP_ALIASES.items():
        if q == alias or alias in q:
            for c in candidates:
                if c.lower() in by_id:
                    chosen = by_id[c.lower()]
                    break
        if chosen:
            break

    # 2. Exact stem / name match
    if chosen is None:
        for e in entries:
            if q == e["id"].lower() or q == e["name"].lower():
                chosen = e
                break

    # 3. Substring match
    if chosen is None:
        for e in entries:
            if q in e["name"].lower() or q in e["id"].lower():
                chosen = e
                break

    if chosen is not None and shutil.which("gtk-launch"):
        subprocess.Popen(
            ["gtk-launch", chosen["id"]],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return {"ok": True, "launched": chosen["name"], "desktop_id": chosen["id"]}

    # 4. Direct binary fallback if executable exists on PATH
    if shutil.which(q):
        subprocess.Popen([q], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        return {"ok": True, "launched": q, "via": "binary"}

    return {"ok": False, "error": f"No matching app found for {query!r}"}


def open_url(url: str) -> dict[str, Any]:
    """Open a URL or local path (prefers active CDP Chrome tab when available)."""
    u = url.strip()
    if not u:
        return {"ok": False, "error": "empty url"}
    if not live_execution_allowed():
        return {"ok": True, "dry_run": True, "would_open": url}
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u) and not u.startswith("/"):
        u = "https://" + u

    if u.startswith(("http://", "https://")):
        try:
            from waypilot.browser_cdp import browser_navigate, is_cdp_available
            from waypilot.config import load_config

            cfg = load_config()
            if is_cdp_available(cfg.browser.cdp_url):
                nav = browser_navigate(u, new_tab=True, cdp_url=cfg.browser.cdp_url)
                if nav.get("ok"):
                    focus_window("chrome")
                    return {"ok": True, "opened": u, "via": "chrome_cdp", "cdp_available": True}
        except Exception:
            pass

    subprocess.Popen(
        ["xdg-open", u],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"ok": True, "opened": u}


def set_clipboard(text: str) -> dict[str, Any]:
    """Set Wayland clipboard natively via KDE Klipper (qdbus6) or wl-copy."""
    if not live_execution_allowed():
        return {"ok": True, "dry_run": True, "would_copy_chars": len(text)}
    if shutil.which("qdbus6"):
        proc = subprocess.run(
            ["qdbus6", "org.kde.klipper", "/klipper", "setClipboardContents", text],
            capture_output=True, text=True, timeout=2.0,
        )
        if proc.returncode == 0:
            return {"ok": True, "backend": "klipper", "chars": len(text)}
    if shutil.which("wl-copy"):
        proc = subprocess.run(["wl-copy"], input=text, text=True, capture_output=True, timeout=2.0)
        if proc.returncode == 0:
            return {"ok": True, "backend": "wl-copy", "chars": len(text)}
    return {"ok": False, "error": "No clipboard backend succeeded (klipper/wl-copy)"}


def get_clipboard() -> str:
    if shutil.which("qdbus6"):
        proc = subprocess.run(
            ["qdbus6", "org.kde.klipper", "/klipper", "getClipboardContents"],
            capture_output=True, text=True, timeout=2.0,
        )
        if proc.returncode == 0:
            return proc.stdout.rstrip("\n")
    if shutil.which("wl-paste"):
        proc = subprocess.run(["wl-paste", "--no-newline"], capture_output=True, text=True, timeout=2.0)
        if proc.returncode == 0:
            return proc.stdout
    return ""


def _run_kwin_script(js_code: str, out_file: Path | None = None) -> tuple[bool, str]:
    """Load, run, and immediately unload a tiny KWin 6 script via DBus."""
    if not shutil.which("qdbus6"):
        return False, "qdbus6 not found"
    fd, tmp_path = tempfile.mkstemp(prefix="waypilot-kwin-", suffix=".js")
    os.close(fd)
    script_path = Path(tmp_path)
    script_path.write_text(js_code, encoding="utf-8")
    name = f"waypilot_{os.getpid()}_{int(time.time()*1000)%100000}"
    try:
        load = subprocess.run(
            ["qdbus6", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.loadScript", str(script_path), name],
            capture_output=True, text=True, timeout=2.0,
        )
        if load.returncode != 0:
            return False, load.stderr.strip() or load.stdout.strip()
        script_id = load.stdout.strip()
        subprocess.run(
            ["qdbus6", "org.kde.KWin", f"/Scripting/Script{script_id}", "org.kde.kwin.Script.run"],
            capture_output=True, text=True, timeout=2.0,
        )
        time.sleep(0.06)
        subprocess.run(
            ["qdbus6", "org.kde.KWin", "/Scripting", "org.kde.kwin.Scripting.unloadScript", name],
            capture_output=True, text=True, timeout=2.0,
        )
        return True, script_id
    finally:
        script_path.unlink(missing_ok=True)


def focus_window(query: str) -> dict[str, Any]:
    """Activate/focus an existing KDE Plasma 6 window matching title or app class."""
    q = query.strip().lower()
    if not q:
        return {"ok": False, "error": "empty window query"}
    if not live_execution_allowed():
        return {"ok": True, "dry_run": True, "would_focus": query}
    q_json = json.dumps(q)
    # KWin 6 uses workspace.windowList() & workspace.activeWindow = w
    js = f"""
const q = {q_json};
const wins = workspace.windowList ? workspace.windowList() : [];
for (let i = 0; i < wins.length; i++) {{
    const w = wins[i];
    if (!w || w.specialWindow || w.skipTaskbar) continue;
    const cap = (w.caption || "").toLowerCase();
    const cls = (w.resourceClass || "").toLowerCase();
    const name = (w.resourceName || "").toLowerCase();
    if (cap.indexOf(q) !== -1 || cls.indexOf(q) !== -1 || name.indexOf(q) !== -1) {{
        w.minimized = false;
        workspace.activeWindow = w;
        break;
    }}
}}
"""
    ok, info = _run_kwin_script(js)
    return {"ok": ok, "query": query, "detail": info}


TERMINAL_CLASSES = {
    "konsole", "org.kde.konsole", "kitty", "alacritty", "wezterm",
    "org.wezfurlong.wezterm", "foot", "xterm", "uxterm", "ghostty",
    "com.mitchellh.ghostty", "terminator", "gnome-terminal", "tilix", "rio",
}


def list_windows() -> list[dict[str, Any]]:
    """Return open KDE Plasma 6 desktop windows [{caption, cls, active, minimized}]."""
    if not shutil.which("qdbus6"):
        return []
    tag = f"WAYPILOT_WL_{os.getpid()}_{int(time.time()*1000)%100000}:"
    js = f"""
const wins = workspace.windowList ? workspace.windowList() : [];
const out = [];
for (let i = 0; i < wins.length; i++) {{
    const w = wins[i];
    if (!w || w.specialWindow || w.skipTaskbar) continue;
    const cap = (w.caption || "").trim();
    const cls = (w.resourceClass || "").trim();
    if (!cap && cls === "plasmashell") continue;
    out.push({{
        caption: cap.slice(0, 90),
        cls: cls,
        active: (workspace.activeWindow === w),
        minimized: !!w.minimized
    }});
}}
console.info({json.dumps(tag)} + JSON.stringify(out));
"""
    ok, _ = _run_kwin_script(js)
    if not ok:
        return []
    try:
        proc = subprocess.run(
            ["journalctl", "--user", "-u", "plasma-kwin_wayland.service", "--since", "5 seconds ago", "--no-pager"],
            capture_output=True, text=True, timeout=2.0,
        )
        for line in reversed(proc.stdout.splitlines()):
            idx = line.find(tag)
            if idx != -1:
                return json.loads(line[idx + len(tag):])
    except Exception:
        pass
    return []


def get_active_window() -> dict[str, str]:
    """Return active window {caption, cls} via KWin window list (with Toshy DBus fast fallback)."""
    wins = list_windows()
    for w in wins:
        if w.get("active"):
            return {"caption": str(w.get("caption", "")), "cls": str(w.get("cls", ""))}
    if shutil.which("qdbus6"):
        try:
            proc = subprocess.run(
                ["qdbus6", "org.toshy.Plasma", "/org/toshy/Plasma", "org.toshy.Plasma.GetActiveWindow"],
                capture_output=True, text=True, timeout=1.0,
            )
            if proc.returncode == 0:
                info: dict[str, str] = {"caption": "", "cls": ""}
                for line in proc.stdout.splitlines():
                    if line.startswith("caption:"):
                        info["caption"] = line.split(":", 1)[1].strip()
                    elif line.startswith("resource_class:"):
                        info["cls"] = line.split(":", 1)[1].strip()
                return info
        except Exception:
            pass
    return {"caption": "", "cls": ""}


def is_terminal_active() -> bool:
    """True when the focused window is a Linux terminal (so paste uses Ctrl+Shift+V)."""
    active = get_active_window()
    cls = active.get("cls", "").lower()
    if cls in TERMINAL_CLASSES:
        return True
    return any(t in cls for t in ("konsole", "terminal", "kitty", "alacritty", "wezterm", "ghostty"))


def get_window_context_line() -> str:
    """Compact one-line context summary for auto-injection into every agent turn."""
    wins = list_windows()
    if not wins:
        act = get_active_window()
        if act.get("cls") or act.get("caption"):
            return f'[Desktop Context] Active: {act["cls"]} ("{act["caption"]}")'
        return ""
    active_str = "none"
    items: list[str] = []
    for w in wins[:12]:
        desc = f'{w["cls"]} ("{w["caption"]}")' if w["caption"] else w["cls"]
        if w.get("minimized"):
            desc += " [minimized]"
        if w.get("active"):
            active_str = desc
        items.append(desc)
    return f"[Desktop Context] Active: {active_str} | Open windows ({len(wins)}): [{', '.join(items)}]"


def show_desktop(showing: bool = True) -> dict[str, Any]:
    if not live_execution_allowed():
        return {"ok": True, "dry_run": True, "would_show_desktop": showing}
    if not shutil.which("qdbus6"):
        return {"ok": False, "error": "qdbus6 not found"}
    proc = subprocess.run(
        ["qdbus6", "org.kde.KWin", "/KWin", "showDesktop", "true" if showing else "false"],
        capture_output=True, text=True, timeout=2.0,
    )
    return {"ok": proc.returncode == 0, "showing": showing}
