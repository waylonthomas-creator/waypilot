"""Chrome DevTools Protocol (CDP) bridge for fast DOM-level tab & webpage control.

Connects to Chrome/Chromium on ``http://127.0.0.1:9222`` (configurable in
``~/.config/waypilot/config.toml`` under ``[browser]``). When CDP is unavailable,
every function returns a clean fallback payload so Qwen4 seamlessly falls back to
``open_url`` / ``focus_window`` / ``see_screen`` without crashing.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.parse
from pathlib import Path
from typing import Any

import httpx
from websockets.sync.client import connect as ws_connect

from waypilot.config import DATA_DIR, load_config
from waypilot.desktop_ops import focus_window, not_allowed

DEFAULT_CDP_URL = "http://127.0.0.1:9222"
CHROME_CANDIDATES = (
    "/opt/google/chrome/chrome",
    "google-chrome-stable",
    "google-chrome",
    "chromium",
    "brave",
)


def _cdp_base(cdp_url: str | None = None) -> str:
    if cdp_url:
        return cdp_url.rstrip("/")
    try:
        return load_config().browser.cdp_url.rstrip("/")
    except Exception:
        return DEFAULT_CDP_URL


def _offline_payload(base: str) -> dict[str, Any]:
    return {
        "ok": False,
        "cdp_available": False,
        "cdp_url": base,
        "error": (
            f"Chrome remote debugging ({base}) is not open. "
            "Fall back to open_url / focus_window('chrome') / see_screen, "
            "or ask the user to launch a CDP-enabled Chrome via 'waypilot chrome'."
        ),
    }


def is_cdp_available(cdp_url: str | None = None, timeout_s: float = 0.35) -> bool:
    base = _cdp_base(cdp_url)
    try:
        with httpx.Client(timeout=timeout_s) as client:
            r = client.get(f"{base}/json/version")
            return r.status_code == 200
    except Exception:
        return False


def get_cdp_version(cdp_url: str | None = None) -> dict[str, Any]:
    base = _cdp_base(cdp_url)
    try:
        with httpx.Client(timeout=0.6) as client:
            r = client.get(f"{base}/json/version")
            if r.status_code == 200:
                data = r.json()
                return {
                    "ok": True,
                    "cdp_available": True,
                    "browser": data.get("Browser", ""),
                    "cdp_url": base,
                }
    except Exception:
        pass
    return _offline_payload(base)


def find_chrome_binary() -> str | None:
    for cand in CHROME_CANDIDATES:
        if cand.startswith("/"):
            if Path(cand).is_file():
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def launch_chrome_with_cdp(
    port: int = 9222,
    profile_dir: Path | str | None = None,
    url: str | None = None,
) -> dict[str, Any]:
    """Launch Chrome with ``--remote-debugging-port=<port>`` and a persistent profile.

    Chrome 136+ disables remote debugging on the default ``~/.config/google-chrome``
    directory for security, so Waypilot uses a dedicated persistent profile under
    ``~/.local/share/waypilot/chrome-profile`` by default (keeping cookies & logins).
    """
    if (blocked := not_allowed("would_launch", "Chrome")) is not None:
        return blocked
    if is_cdp_available(f"http://127.0.0.1:{port}"):
        return {
            "ok": True,
            "already_running": True,
            "cdp_url": f"http://127.0.0.1:{port}",
        }
    binary = find_chrome_binary()
    if not binary:
        return {"ok": False, "error": "No Chrome/Chromium binary found on this system."}

    prof = Path(profile_dir).expanduser() if profile_dir else (DATA_DIR / "chrome-profile")
    prof.mkdir(parents=True, exist_ok=True)
    cmd = [
        binary,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={prof}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if url:
        cmd.append(url)
    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {
        "ok": True,
        "launched": binary,
        "cdp_url": f"http://127.0.0.1:{port}",
        "profile_dir": str(prof),
    }


def _fetch_raw_pages(base: str) -> list[dict[str, Any]] | None:
    try:
        with httpx.Client(timeout=1.5) as client:
            r = client.get(f"{base}/json/list")
            if r.status_code != 200:
                return None
            items = r.json()
    except Exception:
        return None
    pages: list[dict[str, Any]] = []
    for item in items:
        if item.get("type") != "page":
            continue
        url = str(item.get("url", ""))
        if url.startswith("devtools://") or url.startswith("chrome-extension://"):
            continue
        pages.append(item)
    return pages


def _resolve_tab(pages: list[dict[str, Any]], query: str | int | None) -> dict[str, Any] | None:
    if not pages:
        return None
    if query is None or str(query).strip() == "":
        return pages[0]
    q_str = str(query).strip()
    if q_str.isdigit():
        idx = int(q_str)
        if 1 <= idx <= len(pages):
            return pages[idx - 1]
    q_low = q_str.lower()
    for p in pages:
        if q_low in str(p.get("title", "")).lower() or q_low in str(p.get("url", "")).lower() or q_str == str(p.get("id", "")):
            return p
    return None


def _cdp_call(ws_url: str, method: str, params: dict[str, Any] | None = None, timeout_s: float = 4.0) -> dict[str, Any]:
    with ws_connect(ws_url, max_size=8 * 1024 * 1024, open_timeout=timeout_s, close_timeout=1.0) as ws:
        req = {"id": 1, "method": method, "params": params or {}}
        ws.send(json.dumps(req))
        while True:
            raw = ws.recv(timeout=timeout_s)
            msg = json.loads(raw)
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} error: {msg['error']}")
                return msg.get("result", {})


def _cdp_eval(ws_url: str, expression: str, timeout_s: float = 4.0) -> Any:
    res = _cdp_call(
        ws_url,
        "Runtime.evaluate",
        {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": False,
            "userGesture": True,  # some pages and lists only react to a person
        },
        timeout_s=timeout_s,
    )
    if "exceptionDetails" in res:
        desc = res["exceptionDetails"].get("exception", {}).get("description") or str(res["exceptionDetails"])
        raise RuntimeError(f"Page JS error: {desc}")
    return res.get("result", {}).get("value")


def browser_list_tabs(cdp_url: str | None = None) -> dict[str, Any]:
    base = _cdp_base(cdp_url)
    pages = _fetch_raw_pages(base)
    if pages is None:
        return _offline_payload(base)
    tabs = [
        {
            "idx": i,
            "id": p.get("id", ""),
            "title": str(p.get("title", ""))[:100],
            "url": str(p.get("url", ""))[:180],
        }
        for i, p in enumerate(pages, start=1)
    ]
    return {"ok": True, "count": len(tabs), "tabs": tabs}


def browser_switch_tab(query: str | int, cdp_url: str | None = None, focus_chrome: bool = True) -> dict[str, Any]:
    if (blocked := not_allowed("would_switch_tab", query)) is not None:
        return blocked
    base = _cdp_base(cdp_url)
    pages = _fetch_raw_pages(base)
    if pages is None:
        return _offline_payload(base)
    tab = _resolve_tab(pages, query)
    if tab is None:
        return {
            "ok": False,
            "error": f"No open Chrome tab matches {query!r}",
            "tabs": [{"idx": i, "title": p.get("title", ""), "url": p.get("url", "")} for i, p in enumerate(pages, 1)],
        }
    try:
        with httpx.Client(timeout=1.5) as client:
            client.get(f"{base}/json/activate/{tab['id']}")
    except Exception as ex:
        return {"ok": False, "error": f"Failed to activate tab: {ex}"}
    if focus_chrome:
        try:
            focus_window("chrome")
        except Exception:
            pass
    return {"ok": True, "switched_to": {"id": tab.get("id"), "title": tab.get("title"), "url": tab.get("url")}}


def browser_navigate(
    url: str,
    tab_query: str | int | None = None,
    new_tab: bool = False,
    cdp_url: str | None = None,
) -> dict[str, Any]:
    if (blocked := not_allowed("would_navigate", url)) is not None:
        return blocked
    base = _cdp_base(cdp_url)
    u = url.strip()
    if not u:
        return {"ok": False, "error": "empty url"}
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u):
        u = "https://" + u

    pages = _fetch_raw_pages(base)
    if pages is None:
        return _offline_payload(base)

    if new_tab or not pages:
        encoded = urllib.parse.quote(u, safe=":/?&=#%+~@")
        try:
            with httpx.Client(timeout=2.5) as client:
                r = client.put(f"{base}/json/new?{encoded}")
                if r.status_code >= 400:
                    r = client.get(f"{base}/json/new?{encoded}")
                r.raise_for_status()
                info = r.json()
            return {"ok": True, "new_tab": True, "id": info.get("id"), "url": u}
        except Exception as ex:
            return {"ok": False, "error": f"Failed to open new Chrome tab: {ex}"}

    tab = _resolve_tab(pages, tab_query)
    if tab is None or not tab.get("webSocketDebuggerUrl"):
        return {"ok": False, "error": f"Tab not found or missing debugger WS for {tab_query!r}"}
    try:
        _cdp_call(tab["webSocketDebuggerUrl"], "Page.navigate", {"url": u})
        return {"ok": True, "navigated": u, "tab_title": tab.get("title", "")}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}


def tab_in_window(caption: str, cdp_url: str | None = None) -> str | None:
    """The id of the page that a Chrome window with this caption shows, or None.

    Chrome with debugging is a separate profile, so the window in front can belong to a Chrome that
    cannot be controlled this way. A click must not go to a page the user is not looking at.
    """
    def plain(text: Any) -> str:
        return " ".join(str(text).split())

    shown = plain(caption)
    pages = _fetch_raw_pages(_cdp_base(cdp_url)) or []
    # Captions are cut to 90 characters, and other titles can begin with the same words.
    fits = [p for p in pages if (t := plain(p.get("title", ""))) and (shown == t[:len(shown)] if len(shown) >= 88 else shown == t or shown.startswith(f"{t} - "))]
    return str(fits[0]["id"]) if len(fits) == 1 and fits[0].get("id") else None


def browser_get_elements(
    filter_text: str = "",
    limit: int = 60,
    tab_query: str | int | None = None,
    cdp_url: str | None = None,
) -> dict[str, Any]:
    """Return clickable/fillable DOM elements tagged with ``data-waypilot-id``."""
    base = _cdp_base(cdp_url)
    pages = _fetch_raw_pages(base)
    if pages is None:
        return _offline_payload(base)
    tab = _resolve_tab(pages, tab_query)
    if tab is None or not tab.get("webSocketDebuggerUrl"):
        return {"ok": False, "error": f"No matching Chrome tab for {tab_query!r}"}

    limit = max(5, min(150, int(limit)))
    filt_js = json.dumps(filter_text.strip().lower())
    js = f"""(() => {{
      const filt = {filt_js};
      const limit = {limit};
      const sel = 'a,button,input,textarea,select,[role="button"],[role="link"],[role="tab"],[role="menuitem"],[role="combobox"],[role="option"],[role="checkbox"],[role="radio"],[role="switch"],summary,[contenteditable="true"]';
      const nodes = Array.from(document.querySelectorAll(sel));
      const out = [];
      let nextId = 1;
      const texts = new Map();
      for (const el of nodes) {{
        el.removeAttribute('data-waypilot-id');
      }}
      for (const el of nodes) {{
        const st = window.getComputedStyle(el);
        if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) continue;
        const r = el.getBoundingClientRect();
        if (r.width < 4 || r.height < 4) continue;
        if (!filt && (r.bottom < 0 || r.top > window.innerHeight + 600)) continue;
        const tag = el.tagName.toLowerCase();
        const role = el.getAttribute('role') || '';
        const type = el.getAttribute('type') || '';
        let named = el.labels && el.labels[0] ? el.labels[0].innerText : '';
        const before = el.previousElementSibling;  // words beside a field that are not linked to it
        const plain = tag === 'select' || (tag === 'input' && type !== 'checkbox' && type !== 'radio');
        if (!named && !el.getAttribute('aria-label') && plain && before && !before.htmlFor && !before.matches(sel)) named = (before.innerText || '').slice(0, 40);
        const pic = el.querySelector('img[alt]');
        const alt = el.getAttribute('aria-label') || el.getAttribute('title') || (pic ? pic.getAttribute('alt') : '');
        // A select holds the text of all its options, and an icon button often only a number or a symbol.
        const own = tag === 'select' ? '' : (el.innerText || '');
        const text = ((/\\p{{L}}/u.test(own) ? own : '') || named || alt || own || el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('placeholder') || el.value || '').replace(/\\s+/g, ' ').trim();
        const href = tag === 'a' ? (el.getAttribute('href') || '').slice(0, 100) : '';
        const hay = (text + ' ' + role + ' ' + type + ' ' + href).toLowerCase();
        if (filt && !hay.includes(filt)) continue;
        if (!text && tag !== 'input' && tag !== 'textarea' && tag !== 'select') continue;
        let inside = false;  // a button within a link of the same text is one thing to click
        for (let p = el.parentElement; p && !inside; p = p.parentElement) inside = !!text && texts.get(p) === text;
        if (inside) continue;
        texts.set(el, text);
        const id = nextId++;
        el.setAttribute('data-waypilot-id', String(id));
        const item = {{
          id,
          tag,
          text: text.slice(0, 80),
        }};
        if (role) item.role = role;
        if (type && tag === 'input') item.type = type;
        if (el.getAttribute('placeholder')) item.placeholder = el.getAttribute('placeholder').slice(0, 50);
        if (href) item.href = href;
        if (type === 'checkbox' || type === 'radio') item.checked = el.checked;
        if (r.top >= window.innerHeight) item.below = true;  // only visible after scrolling
        out.push(item);
        if (out.length >= limit) break;
      }}
      return {{ title: document.title, url: location.href, count: out.length, elements: out }};
    }})()"""
    try:
        res = _cdp_eval(tab["webSocketDebuggerUrl"], js)
        return {"ok": True, **(res or {})}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}


def browser_click(wp_id: int, tab_query: str | int | None = None, cdp_url: str | None = None) -> dict[str, Any]:
    """Click a DOM element previously tagged by ``browser_get_elements``."""
    if (blocked := not_allowed("would_browser_click", int(wp_id))) is not None:
        return blocked
    base = _cdp_base(cdp_url)
    pages = _fetch_raw_pages(base)
    if pages is None:
        return _offline_payload(base)
    tab = _resolve_tab(pages, tab_query)
    if tab is None or not tab.get("webSocketDebuggerUrl"):
        return {"ok": False, "error": f"No matching Chrome tab for {tab_query!r}"}

    js = f"""(() => {{
      const el = document.querySelector('[data-waypilot-id="{int(wp_id)}"]');
      if (!el) return {{ ok: false, error: 'Element id {int(wp_id)} not found. Call browser_get_elements() first.' }};
      el.scrollIntoView({{ block: 'center', inline: 'center' }});
      try {{ el.focus(); }} catch (e) {{}}
      if (el.tagName === 'SELECT' && el.showPicker) el.showPicker(); else el.click();  // click() does not open a list
      return {{
        ok: true,
        clicked_id: {int(wp_id)},
        tag: el.tagName.toLowerCase(),
        text: (el.innerText || el.getAttribute('aria-label') || el.value || '').replace(/\\s+/g, ' ').trim().slice(0, 80),
        url: location.href,
        title: document.title
      }};
    }})()"""
    try:
        return _cdp_eval(tab["webSocketDebuggerUrl"], js) or {"ok": False, "error": "empty js result"}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}


def browser_fill(
    wp_id: int,
    text: str,
    press_enter: bool = False,
    clear: bool = True,
    tab_query: str | int | None = None,
    cdp_url: str | None = None,
) -> dict[str, Any]:
    """Fill an input/textarea/contenteditable element cleanly (React/Vue compatible)."""
    if (blocked := not_allowed("would_browser_fill", int(wp_id))) is not None:
        return blocked
    base = _cdp_base(cdp_url)
    pages = _fetch_raw_pages(base)
    if pages is None:
        return _offline_payload(base)
    tab = _resolve_tab(pages, tab_query)
    if tab is None or not tab.get("webSocketDebuggerUrl"):
        return {"ok": False, "error": f"No matching Chrome tab for {tab_query!r}"}

    val_js = json.dumps(str(text))
    clear_js = "true" if clear else "false"
    enter_js = "true" if press_enter else "false"
    js = f"""(() => {{
      const el = document.querySelector('[data-waypilot-id="{int(wp_id)}"]');
      if (!el) return {{ ok: false, error: 'Element id {int(wp_id)} not found. Call browser_get_elements() first.' }};
      el.scrollIntoView({{ block: 'center', inline: 'center' }});
      el.focus();
      const val = {val_js};
      const tag = el.tagName.toLowerCase();
      if (tag === 'input' || tag === 'textarea') {{
        const proto = tag === 'textarea' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
        const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
        const nextVal = {clear_js} ? val : ((el.value || '') + val);
        if (setter) setter.call(el, nextVal); else el.value = nextVal;
        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
      }} else if (el.isContentEditable) {{
        el.textContent = {clear_js} ? val : ((el.textContent || '') + val);
        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
      }} else {{
        return {{ ok: false, error: 'Element is not editable: ' + tag }};
      }}
      if ({enter_js}) {{
        el.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }}));
        el.dispatchEvent(new KeyboardEvent('keyup', {{ key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }}));
        if (el.form && typeof el.form.requestSubmit === 'function') {{
          try {{ el.form.requestSubmit(); }} catch (e) {{}}
        }}
      }}
      return {{ ok: true, filled_id: {int(wp_id)}, tag, chars: val.length, press_enter: {enter_js} }};
    }})()"""
    try:
        return _cdp_eval(tab["webSocketDebuggerUrl"], js) or {"ok": False, "error": "empty js result"}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}


def browser_read_page(
    max_chars: int = 4000,
    tab_query: str | int | None = None,
    cdp_url: str | None = None,
) -> dict[str, Any]:
    """Read visible text of the active (or specified) Chrome tab."""
    base = _cdp_base(cdp_url)
    pages = _fetch_raw_pages(base)
    if pages is None:
        return _offline_payload(base)
    tab = _resolve_tab(pages, tab_query)
    if tab is None or not tab.get("webSocketDebuggerUrl"):
        return {"ok": False, "error": f"No matching Chrome tab for {tab_query!r}"}

    cap = max(200, min(16000, int(max_chars)))
    js = f"""(() => {{
      const raw = (document.body && document.body.innerText) ? document.body.innerText : '';
      const clean = raw.replace(/\\n{{3,}}/g, '\\n\\n').trim();
      return {{
        title: document.title,
        url: location.href,
        total_chars: clean.length,
        truncated: clean.length > {cap},
        text: clean.slice(0, {cap})
      }};
    }})()"""
    try:
        res = _cdp_eval(tab["webSocketDebuggerUrl"], js)
        return {"ok": True, **(res or {})}
    except Exception as ex:
        return {"ok": False, "error": str(ex)}
