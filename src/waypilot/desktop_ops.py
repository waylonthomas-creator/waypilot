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
from waypilot.control_bus import is_emergency_stopped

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
    "console": ["org.kde.konsole", "konsole"],  # how speech recognition spells it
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
    Path.home() / ".local" / "share" / "flatpak" / "exports" / "share" / "applications",
    Path("/var/lib/flatpak/exports/share/applications"),
]


_PROPER_NAMES = {
    "systemsettings": "System Settings", "kdesystemsettings": "System Settings", "code": "VS Code", "code-oss": "VS Code", "vscodium": "VSCodium",
    "lemonade-app": "Lemonade", "lemonade-web-app": "Lemonade",
}


def app_name(cls: str) -> str:
    """What people call it: 'org.kde.dolphin' -> 'Dolphin', 'google-chrome' -> 'Google Chrome'. A title with spaces stays as it is."""
    cls = cls.strip()
    if " " in cls:
        return cls
    if re.match(r"(?:chrome|crx|msedge)[-_][a-z]{32}\b", cls, re.I):
        return "a web app"  # its class is only a code
    last = cls.removesuffix(".desktop").rsplit(".", 1)[-1]
    return _PROPER_NAMES.get(last.lower()) or re.sub(r"[-_]+", " ", last).strip().title()


def not_allowed(would: str, value: Any) -> dict[str, Any] | None:
    """The result to return instead of acting, or None if acting for real is allowed.

    Every function that changes the desktop or browser calls this first, so dry run and
    Emergency Stop hold for typed, voice, workflow and MCP requests alike.
    """
    if not live_execution_allowed():
        return {"ok": True, "dry_run": True, would: value}
    if is_emergency_stopped():
        return {"ok": False, "emergency_stop": True, "error": "Emergency Stop is active (press ⌃⌥U to resume)"}
    return None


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
    if (blocked := not_allowed("would_launch", query)) is not None:
        return blocked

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

    def alias_target(matches) -> dict[str, str] | None:
        for alias, candidates in APP_ALIASES.items():
            if matches(alias):
                for c in candidates:
                    if c.lower() in by_id:
                        return by_id[c.lower()]
        return None

    # Exact names win, so that "NVIDIA Settings" does not open System Settings.
    chosen = (
        alias_target(lambda alias: q == alias)
        or next((e for e in entries if q in (e["id"].lower(), e["name"].lower())), None)
        or next((e for e in entries if q in e["name"].lower() or q in e["id"].lower()), None)
        or alias_target(lambda alias: re.search(rf"\b{re.escape(alias)}\b", q) is not None)
    )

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
    if (blocked := not_allowed("would_open", url)) is not None:
        return blocked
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
    if (blocked := not_allowed("would_copy_chars", len(text))) is not None:
        return blocked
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


def _new_tag() -> str:
    return f"WAYPILOT_WL_{os.getpid()}_{time.monotonic_ns()}:"


def _read_kwin_reply(tag: str) -> tuple[bool, Any]:
    """Read what a KWin script printed after tag. Returns (found, value); the journal can lag a little."""
    for attempt in range(4):
        try:
            proc = subprocess.run(
                ["journalctl", "--user", "-u", "plasma-kwin_wayland.service", "--since", "5 seconds ago", "--no-pager"],
                capture_output=True, text=True, timeout=2.0,
            )
            for line in reversed(proc.stdout.splitlines()):
                idx = line.find(tag)
                if idx != -1:
                    return True, json.loads(line[idx + len(tag):])
        except Exception:
            pass
        if attempt < 3:
            time.sleep(0.05)
    return False, None


def focus_window(query: str) -> dict[str, Any]:
    """Activate/focus an existing KDE Plasma 6 window matching title or app class."""
    q = query.strip().lower()
    if not q:
        return {"ok": False, "error": "empty window query"}
    if (blocked := not_allowed("would_focus", query)) is not None:
        return blocked
    # "files" and "terminal" are not in any window title, so also try the app names they stand for.
    names = [q, *(c.lower() for c in APP_ALIASES.get(q, []))]
    tag = _new_tag()
    # KWin 6 uses workspace.windowList() & workspace.activeWindow = w
    js = f"""
const names = {json.dumps(names)};
const wins = workspace.windowList ? workspace.windowList() : [];
let best = null, bestScore = 0;
for (let i = 0; i < wins.length; i++) {{
    const w = wins[i];
    if (!w || w.specialWindow || w.skipTaskbar) continue;
    const cap = (w.caption || "").toLowerCase();
    const cls = (w.resourceClass || "").toLowerCase();
    const name = (w.resourceName || "").toLowerCase();
    let score = 0;
    for (const q of names) {{
        if (cls === q || name === q) score = Math.max(score, 3);
        else if (cls.indexOf(q) !== -1 || name.indexOf(q) !== -1) score = Math.max(score, 2);
        else if (cap.indexOf(q) !== -1) score = Math.max(score, 1);
    }}
    if (score > bestScore) {{ best = w; bestScore = score; }}
}}
if (best) {{
    const w = best;
    w.minimized = false;
    workspace.activeWindow = w;
}}
console.info({json.dumps(tag)} + JSON.stringify(best ? {{caption: (best.caption || "").slice(0, 90), cls: best.resourceClass || ""}} : null));
"""
    ok, info = _run_kwin_script(js)
    if not ok:
        return {"ok": False, "query": query, "error": f"KWin could not run the request: {info}"}
    replied, window = _read_kwin_reply(tag)
    if not replied:
        return {"ok": True, "query": query, "verified": False, "detail": "KWin did not confirm which window got focus"}
    if window is None:
        return {"ok": False, "query": query, "error": f"No open window matches {query!r}"}
    return {"ok": True, "query": query, "verified": True, "focused": window}


TERMINAL_CLASSES = {
    "konsole", "org.kde.konsole", "kitty", "alacritty", "wezterm",
    "org.wezfurlong.wezterm", "foot", "xterm", "uxterm", "ghostty",
    "com.mitchellh.ghostty", "terminator", "gnome-terminal", "tilix", "rio",
}


def list_windows(with_id: bool = False) -> list[dict[str, Any]]:
    """Return open KDE Plasma 6 desktop windows [{caption, cls, active, minimized, monitor}]."""
    if not shutil.which("qdbus6"):
        return []
    tag = _new_tag()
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
        minimized: !!w.minimized,
        monitor: w.output ? w.output.name : ""{", id: String(w.internalId)" if with_id else ""}
    }});
}}
console.info({json.dumps(tag)} + JSON.stringify(out));
"""
    ok, _ = _run_kwin_script(js)
    if not ok:
        return []
    _replied, wins = _read_kwin_reply(tag)
    return wins or []


def get_active_window() -> dict[str, str]:
    """Return active window {caption, cls, id} (id may be missing) via KWin window list (with Toshy DBus fast fallback)."""
    wins = list_windows(with_id=True)
    for w in wins:
        if w.get("active"):
            return {k: str(w.get(k, "")) for k in ("caption", "cls", "id")}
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


def wrong_window(expected: str) -> str | None:
    """Why typing must not go ahead, or None if the window that would receive it is the expected one."""
    want = expected.strip().lower()
    if not want:
        return "Name the window that should receive the text, e.g. window='konsole'."
    active = get_active_window()
    have = f"{active.get('cls', '')} {active.get('caption', '')}".strip().lower()
    if not have:
        return "Could not tell which window is active, so nothing was typed."
    if any(name in have for name in (want, *(c.lower() for c in APP_ALIASES.get(want, [])))):
        return None
    return f"Nothing was typed: {app_name(str(active.get('cls') or '')) or 'another window'} ({active.get('caption')!r}) is in front, not {app_name(expected)}. Call focus_window first."


def qdbus(*args: str) -> str | None:
    try:
        proc = subprocess.run(["qdbus6", *args], capture_output=True, text=True, timeout=2.0)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


_BRIGHTNESS = "org.kde.ScreenBrightness"
_BRIGHTNESS_PATH = "/org/kde/ScreenBrightness"


def _brightness_displays() -> list[dict[str, Any]]:
    """Screens whose brightness KDE can change: [{path, label, internal}]."""
    found = []
    for name in (qdbus(_BRIGHTNESS, _BRIGHTNESS_PATH, f"{_BRIGHTNESS}.DisplaysDBusNames") or "").split():
        path = f"{_BRIGHTNESS_PATH}/{name}"
        found.append({
            "path": path,
            "label": qdbus(_BRIGHTNESS, path, f"{_BRIGHTNESS}.Display.Label") or name,
            "internal": qdbus(_BRIGHTNESS, path, f"{_BRIGHTNESS}.Display.IsInternal") == "true",
        })
    return found


def _pick_brightness_displays(monitor: str, displays: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The screens meant by monitor, or by default the watched one. Empty if that is unclear."""
    from waypilot.monitors import is_built_in, match_monitor
    from waypilot.screen_layout import find_output, get_outputs, read_stream_frame

    q = monitor.strip().lower()
    if q in ("all", "both", "every"):
        return displays
    by_label = [d for d in displays if q and q in d["label"].lower()]
    if len(by_label) == 1:
        return by_label
    outputs = get_outputs()
    frame = read_stream_frame()
    watched = find_output(frame, outputs) if frame else None
    target = match_monitor(monitor, outputs, watched) if q else watched
    if target is None:
        return displays if not q and len(displays) == 1 else []
    # KDE's brightness service gives no connector names, only whether a screen is built in.
    same_kind = [d for d in displays if d["internal"] == is_built_in(target)]
    outputs_of_kind = [o for o in outputs if is_built_in(o) == is_built_in(target)]
    return same_kind if len(same_kind) == len(outputs_of_kind) == 1 else []


def _set_brightness(percent: int | None, change: int, monitor: str) -> dict[str, Any]:
    displays = _brightness_displays()
    if not displays:
        return {"ok": False, "error": "KDE offers no brightness control for these screens"}
    chosen = _pick_brightness_displays(monitor, displays)
    if not chosen:
        return {
            "ok": False,
            "error": "Not clear which screen to change, or KDE cannot change its brightness. Nothing was changed.",
            "screens": [d["label"] for d in displays],
        }
    iface = f"{_BRIGHTNESS}.Display"
    result: dict[str, int] = {}
    was: dict[str, int] = {}
    for d in chosen:
        try:
            top = int(qdbus(_BRIGHTNESS, d["path"], f"{iface}.MaxBrightness") or 0)
            now = int(qdbus(_BRIGHTNESS, d["path"], f"{iface}.Brightness") or 0)
            if top <= 0:
                continue
            before = round(now * 100 / top)
            goal = percent if percent is not None else before + change
            goal = max(5, min(100, goal))  # never fully dark
            qdbus(_BRIGHTNESS, d["path"], f"{iface}.SetBrightness", str(round(top * goal / 100)), "0")
            now = int(qdbus(_BRIGHTNESS, d["path"], f"{iface}.Brightness") or 0)
        except ValueError:
            continue
        was[d["label"]], result[d["label"]] = before, round(now * 100 / top)
    if not result:
        return {"ok": False, "error": "KDE did not accept the brightness change"}
    return {
        "ok": True,
        "brightness_percent": result,
        "was_percent": was,
        "report": " ".join(f"Brightness {was[name]} to {now} percent on {name}." for name, now in result.items()),
    }


_SINK = "@DEFAULT_AUDIO_SINK@"


def get_volume() -> tuple[int | None, bool]:
    """(volume in percent or None if unknown, muted)"""
    try:
        now = subprocess.run(["wpctl", "get-volume", _SINK], capture_output=True, text=True, timeout=2.0).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None, False
    level = re.search(r"([\d.]+)", now)
    return round(float(level.group(1)) * 100) if level else None, "MUTED" in now


def _set_volume(percent: int | None, change: int) -> dict[str, Any]:
    if percent is not None:
        amount = f"{max(0, min(100, percent))}%"
    else:
        amount = f"{abs(change)}%{'+' if change >= 0 else '-'}"
    before, _muted = get_volume()
    try:
        proc = subprocess.run(["wpctl", "set-volume", "-l", "1.0", _SINK, amount], capture_output=True, text=True, timeout=2.0)
    except (OSError, subprocess.TimeoutExpired) as ex:
        return {"ok": False, "error": f"Volume control is not available: {ex}"}
    if proc.returncode != 0:
        return {"ok": False, "error": proc.stderr.strip() or "wpctl failed"}
    now, muted = get_volume()
    res = {"ok": True, "volume_percent": now, "was_percent": before, "muted": muted}
    if None not in (before, now):
        res["report"] = f"Volume {before} to {now} percent." + (" The sound is still muted." if muted else "")
    return res


def set_level(setting: str, percent: int | None = None, change: int | None = None, monitor: str = "") -> dict[str, Any]:
    """Set screen brightness or sound volume to a percentage, or change it by some points.

    Brightness applies to the named monitor ('built-in', 'HDMI', 'all'), or else to the watched one.
    """
    if setting not in ("brightness", "volume"):
        return {"ok": False, "error": "setting must be 'brightness' or 'volume'"}
    if (percent is None) == (change is None):
        return {"ok": False, "error": "Give either percent (e.g. 50) or change (e.g. -10)"}
    if (blocked := not_allowed("would_set", f"{setting} {percent}%" if percent is not None else f"{setting} by {change}%")) is not None:
        return blocked
    if setting == "brightness":
        return _set_brightness(percent, change or 0, monitor)
    return _set_volume(percent, change or 0)


def get_window_context_line() -> str:
    """Compact one-line context summary for auto-injection into every agent turn."""
    wins = list_windows()
    if not wins:
        act = get_active_window()
        if act.get("cls") or act.get("caption"):
            return f'[Desktop Context] Active: {act["cls"]} ("{act["caption"]}")'
        return ""
    from waypilot.screen_layout import find_output, get_outputs, read_stream_frame

    outputs = get_outputs()
    frame = read_stream_frame()
    watched = find_output(frame, outputs) if frame and len(outputs) > 1 else None
    active_str = "none"
    items: list[str] = []
    for w in wins[:12]:
        desc = f'{w["cls"]} ("{w["caption"]}")' if w["caption"] else w["cls"]
        if w.get("minimized"):
            desc += " [minimized]"
        elif watched and w.get("monitor") and w["monitor"] != watched.name:
            desc += f" [on monitor {w['monitor']}, which Waypilot is not watching]"
        if w.get("active"):
            active_str = desc
        items.append(desc)
    seen = f" | see_screen and clicks cover monitor {watched.name} only" if watched else ""
    return f"[Desktop Context] Active: {active_str}{seen} | Open windows ({len(wins)}): [{', '.join(items)}]"


def show_desktop(showing: bool = True) -> dict[str, Any]:
    if (blocked := not_allowed("would_show_desktop", showing)) is not None:
        return blocked
    if not shutil.which("qdbus6"):
        return {"ok": False, "error": "qdbus6 not found"}
    proc = subprocess.run(
        ["qdbus6", "org.kde.KWin", "/KWin", "showDesktop", "true" if showing else "false"],
        capture_output=True, text=True, timeout=2.0,
    )
    return {"ok": proc.returncode == 0, "showing": showing}
