"""Opt-in loopback Chrome DevTools Protocol (CDP) bridge for exact Browser DOM precision.

Works with Chrome, Microsoft Edge, Brave, or Electron apps started with:
    --remote-debugging-port=9222

Security invariants:
- Strictly loopback-only (127.0.0.1 / localhost). Never connects to external hosts.
- Never reads or exposes values from password or sensitive autocomplete inputs.
- Fast-fails within ~180 ms when no browser debug port is open, so zero drag on normal tasks.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

_CLOSED_PORT_UNTIL: dict[int, float] = {}
_CLOSED_TTL_S = 30.0


def reset_cdp_probe_cache() -> None:
    """Clear negative-probe cache (e.g., after user launches Chrome with debugging port)."""
    _CLOSED_PORT_UNTIL.clear()

_BROWSER_EXES = ("chrome.exe", "msedge.exe", "brave.exe", "chromium.exe", "vivaldi.exe", "opera.exe", "arc.exe")
_DOM_EXTRACT_JS = r"""(() => {
  const vw = window.innerWidth || 1, vh = window.innerHeight || 1;
  const dpr = window.devicePixelRatio || 1;
  const sx = typeof window.screenX === 'number' ? window.screenX : 0;
  const sy = typeof window.screenY === 'number' ? window.screenY : 0;
  const outerW = window.outerWidth || vw;
  const outerH = window.outerHeight || vh;
  const chromeTop = Math.max(0, outerH - vh - 8);
  const chromeLeft = Math.max(0, Math.round((outerW - vw) / 2));

  function cssPath(el) {
    if (!el || el.nodeType !== 1) return '';
    if (el.id && /^[A-Za-z_][\w\-]*$/.test(el.id)) return '#' + CSS.escape(el.id);
    const dt = el.getAttribute('data-testid') || el.getAttribute('data-test');
    if (dt) return `[data-testid="${dt.replace(/"/g, '\\"')}"]`;
    const parts = [];
    let cur = el;
    for (let i = 0; i < 4 && cur && cur.nodeType === 1 && cur.tagName !== 'HTML'; i++) {
      let sel = cur.tagName.toLowerCase();
      if (cur.id && /^[A-Za-z_][\w\-]*$/.test(cur.id)) {
        parts.unshift('#' + CSS.escape(cur.id));
        break;
      }
      const parent = cur.parentElement;
      if (parent) {
        const siblings = Array.from(parent.children).filter(c => c.tagName === cur.tagName);
        if (siblings.length > 1) sel += `:nth-of-type(${siblings.indexOf(cur) + 1})`;
      }
      parts.unshift(sel);
      cur = parent;
    }
    return parts.join(' > ');
  }

  function isVisible(el, r) {
    if (r.width < 6 || r.height < 6) return false;
    if (r.bottom <= 0 || r.right <= 0 || r.top >= vh || r.left >= vw) return false;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') < 0.05) return false;
    return true;
  }

  function roleFor(el) {
    const ar = (el.getAttribute('role') || '').toLowerCase();
    if (ar) return ar;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'button') return 'button';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'submit' || t === 'button' || t === 'reset') return 'button';
      return 'input';
    }
    if (tag === 'textarea') return 'textarea';
    if (tag === 'select') return 'select';
    if (el.isContentEditable) return 'textbox';
    return tag;
  }

  const sel = 'a[href],button,input,textarea,select,[role="button"],[role="link"],[role="tab"],[role="menuitem"],[role="checkbox"],[role="radio"],[role="switch"],[role="option"],[role="textbox"],[contenteditable="true"],[tabindex="0"]';
  const nodes = Array.from(document.querySelectorAll(sel));
  const items = [];
  for (const el of nodes) {
    if (items.length >= 160) break;
    const r = el.getBoundingClientRect();
    if (!isVisible(el, r)) continue;
    const tag = el.tagName.toLowerCase();
    const itype = tag === 'input' ? (el.getAttribute('type') || '').toLowerCase() : '';
    const isSecret = itype === 'password' || /cc-|card|cvv|csc/i.test(el.getAttribute('autocomplete') || '');
    let label = (
      el.getAttribute('aria-label') ||
      el.getAttribute('title') ||
      el.getAttribute('placeholder') ||
      el.getAttribute('alt') ||
      (el.labels && el.labels[0] ? el.labels[0].innerText : '') ||
      (!isSecret ? (el.innerText || el.value || '') : el.getAttribute('name') || 'Password field')
    );
    label = String(label || '').replace(/\s+/g, ' ').trim().slice(0, 72);
    if (!label && !isSecret && tag !== 'input' && tag !== 'textarea' && tag !== 'select') continue;
    items.push({
      role: roleFor(el),
      text: label || roleFor(el),
      selector: cssPath(el),
      rect: [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)],
      secret: isSecret,
    });
  }
  return {
    url: location.href,
    title: document.title,
    dpr: dpr,
    screenX: sx,
    screenY: sy,
    innerW: vw,
    innerH: vh,
    outerW: outerW,
    outerH: outerH,
    chromeLeft: chromeLeft,
    chromeTop: chromeTop,
    items: items,
  };
})()"""


def is_browser_exe(exe: str) -> bool:
    return (exe or "").strip().lower() in _BROWSER_EXES


def _is_loopback_ws(ws_url: str) -> bool:
    try:
        parsed = urlparse(ws_url)
        return parsed.scheme in ("ws", "wss") and (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")
    except Exception:
        return False


def cdp_launch_tip(exe_name: str = "msedge.exe", port: int = 9222) -> str:
    low = (exe_name or "").lower()
    exe = "chrome.exe" if "chrome" in low else ("brave.exe" if "brave" in low else "msedge.exe")
    return f'{exe} --remote-debugging-port={int(port)} --remote-allow-origins=*'


def discover_cdp_tabs(port: int = 9222, timeout_s: float = 0.14) -> list[dict[str, Any]]:
    """Return active page targets from a loopback browser debug port (negative-cached 30s if closed)."""
    p = int(port)
    now = time.monotonic()
    if now < _CLOSED_PORT_UNTIL.get(p, 0.0):
        return []
    try:
        r = httpx.get(f"http://127.0.0.1:{p}/json/list", timeout=timeout_s)
        if r.status_code != 200:
            _CLOSED_PORT_UNTIL[p] = now + _CLOSED_TTL_S
            return []
        data = r.json()
        if not isinstance(data, list):
            return []
        _CLOSED_PORT_UNTIL.pop(p, None)
        return [
            t for t in data
            if isinstance(t, dict)
            and t.get("type") == "page"
            and not str(t.get("url") or "").startswith("devtools://")
            and _is_loopback_ws(str(t.get("webSocketDebuggerUrl") or ""))
        ]
    except Exception:
        _CLOSED_PORT_UNTIL[p] = now + _CLOSED_TTL_S
        return []


def cdp_version_info(port: int = 9222, timeout_s: float = 0.22) -> Optional[dict[str, Any]]:
    try:
        r = httpx.get(f"http://127.0.0.1:{int(port)}/json/version", timeout=timeout_s)
        if r.status_code == 200:
            data = r.json()
            return data if isinstance(data, dict) else None
    except Exception:
        pass
    return None


def cdp_available(port: int = 9222, timeout_s: float = 0.18) -> bool:
    return cdp_version_info(port=port, timeout_s=timeout_s) is not None


def dom_rect_to_screen(
    rect_css: tuple[float, float, float, float],
    win_rect: Optional[tuple[int, int, int, int]],
    metrics: dict[str, Any],
) -> tuple[int, int, int, int]:
    """Convert CSS viewport coordinates into exact physical Windows desktop pixels.

    Prefers Win32 outer window bounds when supplied (handles Windows 11 invisible frame
    borders and multi-monitor negative offsets accurately); otherwise falls back to
    window.screenX / screenY + chromeTop/chromeLeft scaled by devicePixelRatio.
    """
    dpr = max(1.0, float(metrics.get("dpr") or 1.0))
    inner_w = max(1.0, float(metrics.get("innerW") or 1.0))
    inner_h = max(1.0, float(metrics.get("innerH") or 1.0))
    if win_rect is not None:
        wl, wt, wr, wb = win_rect
        ww = max(1.0, float(wr - wl))
        wh = max(1.0, float(wb - wt))
        # Viewport sits flush at bottom/center inside the outer Win32 window frame (toolbar/tabs at top)
        vp_w = min(ww, inner_w * dpr)
        vp_h = min(wh, inner_h * dpr)
        vp_left = wl + (ww - vp_w) * 0.5
        vp_top = wb - vp_h
    else:
        sx = float(metrics.get("screenX") or 0.0)
        sy = float(metrics.get("screenY") or 0.0)
        vp_left = (sx + float(metrics.get("chromeLeft") or 0.0)) * dpr
        vp_top = (sy + float(metrics.get("chromeTop") or 0.0)) * dpr

    x1 = int(round(vp_left + float(rect_css[0]) * dpr))
    y1 = int(round(vp_top + float(rect_css[1]) * dpr))
    x2 = int(round(vp_left + float(rect_css[2]) * dpr))
    y2 = int(round(vp_top + float(rect_css[3]) * dpr))
    return (x1, y1, max(x1 + 1, x2), max(y1 + 1, y2))


async def _cdp_eval_async(ws_url: str, expression: str, timeout_s: float = 2.0) -> Any:
    import websockets  # type: ignore

    async with websockets.connect(ws_url, open_timeout=timeout_s, close_timeout=0.5, max_size=4 * 1024 * 1024) as ws:
        await ws.send(json.dumps({
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "returnByValue": True, "awaitPromise": False},
        }))
        deadline = asyncio.get_event_loop().time() + timeout_s
        while True:
            rem = max(0.05, deadline - asyncio.get_event_loop().time())
            raw = await asyncio.wait_for(ws.recv(), timeout=rem)
            msg = json.loads(raw)
            if msg.get("id") == 1:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"]))
                res = (msg.get("result") or {}).get("result") or {}
                if (msg.get("result") or {}).get("exceptionDetails"):
                    return None
                return res.get("value")


def _cdp_eval(ws_url: str, expression: str, timeout_s: float = 2.0) -> Any:
    if not _is_loopback_ws(ws_url):
        return None
    try:
        return asyncio.run(_cdp_eval_async(ws_url, expression, timeout_s=timeout_s))
    except Exception:
        return None


def _pick_tab(tabs: list[dict[str, Any]], active_title: str = "") -> Optional[dict[str, Any]]:
    if not tabs:
        return None
    low_t = (active_title or "").strip().lower()
    if low_t:
        for t in tabs:
            tt = str(t.get("title") or "").strip().lower()
            if tt and (tt in low_t or low_t.startswith(tt[:24])):
                return t
    return tabs[0]


def scan_active_browser_dom(
    port: int = 9222,
    win_rect: Optional[tuple[int, int, int, int]] = None,
    active_title: str = "",
    start_id: int = 1,
    timeout_s: float = 0.18,
) -> tuple[list[Any], str]:
    """Scan interactive DOM elements from the active Chromium/Edge tab via loopback CDP.

    Returns (list[SceneElement], tab_url). Returns ([], "") quickly if CDP is off.
    """
    from .screen_map import SceneElement

    tabs = discover_cdp_tabs(port=port, timeout_s=timeout_s)
    tab = _pick_tab(tabs, active_title=active_title)
    if not tab:
        return [], ""
    ws_url = str(tab.get("webSocketDebuggerUrl") or "")
    payload = _cdp_eval(ws_url, _DOM_EXTRACT_JS, timeout_s=1.8)
    if not isinstance(payload, dict):
        return [], ""
    url = str(payload.get("url") or "")
    out: list[SceneElement] = []
    idx = start_id
    for item in payload.get("items") or []:
        try:
            r_css = tuple(float(v) for v in item["rect"])
            if len(r_css) != 4:
                continue
            srect = dom_rect_to_screen(r_css, win_rect, payload)  # type: ignore[arg-type]
            out.append(SceneElement(
                id=idx,
                source="dom",
                role=str(item.get("role") or "element"),
                text=str(item.get("text") or "").strip()[:72],
                rect=srect,
                confidence=0.99,
                selector=str(item.get("selector") or ""),
                tab_url=url,
            ))
            idx += 1
        except Exception:
            continue
    return out, url


def cdp_click(selector: str, port: int = 9222, active_title: str = "") -> tuple[bool, str]:
    """Click an exact DOM element by CSS selector without spending any vision tokens."""
    if not selector:
        return False, "empty_selector"
    tab = _pick_tab(discover_cdp_tabs(port=port), active_title=active_title)
    if not tab:
        return False, "cdp_unavailable"
    js = (
        f"(() => {{ const el = document.querySelector({json.dumps(selector)});"
        f" if (!el) return false;"
        f" el.scrollIntoView({{block:'center', inline:'center'}});"
        f" el.focus(); el.click(); return true; }})()"
    )
    ok = bool(_cdp_eval(str(tab["webSocketDebuggerUrl"]), js, timeout_s=1.8))
    return ok, ("clicked_dom" if ok else "selector_not_found")


def cdp_fill(selector: str, text: str, port: int = 9222, active_title: str = "") -> tuple[bool, str]:
    """Fill a DOM input/textarea/contenteditable using native value setter + input/change events."""
    if not selector:
        return False, "empty_selector"
    tab = _pick_tab(discover_cdp_tabs(port=port), active_title=active_title)
    if not tab:
        return False, "cdp_unavailable"
    js = (
        f"(() => {{ const el = document.querySelector({json.dumps(selector)});"
        f" if (!el) return false;"
        f" el.scrollIntoView({{block:'center'}}); el.focus();"
        f" const val = {json.dumps(text)};"
        f" if (el.isContentEditable) {{ el.textContent = val; }}"
        f" else {{ const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
        f" const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;"
        f" if (setter) setter.call(el, val); else el.value = val; }}"
        f" el.dispatchEvent(new Event('input', {{bubbles:true}}));"
        f" el.dispatchEvent(new Event('change', {{bubbles:true}}));"
        f" return true; }})()"
    )
    ok = bool(_cdp_eval(str(tab["webSocketDebuggerUrl"]), js, timeout_s=1.8))
    return ok, ("filled_dom" if ok else "selector_not_found")


def cdp_scroll(dx: int = 0, dy: int = 420, port: int = 9222, active_title: str = "") -> tuple[bool, str]:
    tab = _pick_tab(discover_cdp_tabs(port=port), active_title=active_title)
    if not tab:
        return False, "cdp_unavailable"
    js = f"(() => {{ window.scrollBy({int(dx)}, {int(dy)}); return true; }})()"
    ok = bool(_cdp_eval(str(tab["webSocketDebuggerUrl"]), js, timeout_s=1.5))
    return ok, ("scrolled_dom" if ok else "cdp_error")


def cdp_page_text(port: int = 9222, active_title: str = "", max_chars: int = 4000) -> str:
    """Return clean visible text from the active browser tab (never includes password input values)."""
    tab = _pick_tab(discover_cdp_tabs(port=port), active_title=active_title)
    if not tab:
        return ""
    js = f"String((document.body && document.body.innerText) || '').slice(0, {int(max_chars)})"
    val = _cdp_eval(str(tab["webSocketDebuggerUrl"]), js, timeout_s=1.8)
    return str(val or "").strip()
