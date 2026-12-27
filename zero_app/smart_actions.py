"""Zero-API Smart Actions engine (#4, #6, #12, #13, #15):
- Universal UI Automation clicker on active window & taskbar ("click Submit", "focus Search")
- Media / Volume / Brightness / System commands (0 API calls!)
- App-specific power modes (Browser, VS Code, Explorer)
- URL & Web Search launcher
- Screenshot capture to Desktop
- Clipboard AI rewrite/summarize with multi-model fallback chain (Gemini 3.5 -> 3.1 -> latest -> OpenRouter free)
"""

from __future__ import annotations

import ctypes
import datetime
import os
import re
import time
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from .config import NVIDIA_NIM_BASE_URL
from .credentials import get_keys, key_pool

# Persistent keep-alive HTTP client for all direct AI text & vision helpers!
_AI_CLIENT = httpx.Client(
    trust_env=False,  # direct provider calls; ignore ambient proxy env (faster + robust)
    timeout=12.0,
    limits=httpx.Limits(max_connections=8, max_keepalive_connections=6, keepalive_expiry=120.0),
)
from .uia_backend import UIABackend
from .win_platform import (
    DriveInput,
    find_target_windows,
    focus_window,
    frontmost_window,
    launch_windows_app,
    list_visible_windows,
    monitor_rect_for_window,
    primary_screen_rect,
)

# Media / System Virtual Keys
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_PLAY_PAUSE = 0xB3


def _tap_vk(vk: int, times: int = 1) -> None:
    user32 = ctypes.windll.user32
    KEYEVENTF_KEYUP = 0x0002
    for _ in range(max(1, times)):
        user32.keybd_event(vk, 0, 0, 0)
        time.sleep(0.015)
        user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        time.sleep(0.02)


def _set_volume_percent(pct: int) -> None:
    """Set Windows master volume via PowerShell audio step heuristic (zero extra deps)."""
    pct = max(0, min(100, int(pct)))
    # Reset to 0 with 50 down taps then step up (fast, 100% reliable without COM pycaw)
    _tap_vk(VK_VOLUME_DOWN, 50)
    _tap_vk(VK_VOLUME_UP, int(round(pct / 2)))


def _set_brightness(delta: int) -> bool:
    """Adjust laptop screen brightness on Windows WMI (safe silent fail on desktops)."""
    import subprocess

    ps = (
        "$b = (Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightness).CurrentBrightness; "
        f"$n = [Math]::Max(10, [Math]::Min(100, $b + ({int(delta)}))); "
        "(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods).WmiSetBrightness(1, $n)"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return r.returncode == 0
    except Exception:
        return False


def take_screenshot_to_desktop() -> Path:
    """Save a crisp PNG screenshot of the primary screen to Desktop."""
    import mss
    from PIL import Image

    desktop = Path(os.path.expanduser("~")) / "Desktop"
    desktop.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    out = desktop / f"Zero_Screenshot_{ts}.png"
    fg_cap = frontmost_window()
    x, y, w, h = monitor_rect_for_window(fg_cap.hwnd) if fg_cap and fg_cap.hwnd else primary_screen_rect()
    mss_cls = getattr(mss, "MSS", mss.mss)
    with mss_cls() as sct:
        raw = sct.grab({"left": x, "top": y, "width": w, "height": h})
        Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX").save(out)
    return out


def universal_uia_click(
    uia: UIABackend,
    target_name: str,
    target_hwnd: int = 0,
    focus_only: bool = False,
    retries: int = 2,
) -> tuple[bool, str, Optional[tuple[int, int, int, int]]]:
    """Find and click/focus ANY visible button/tab/link/input by name via UIA (0 API calls)
    with self-healing retries (#4 & #15)."""
    q = (target_name or "").strip().strip('"').strip("'").lower()
    if not q:
        return False, "empty_target", None

    # 1. Check taskbar first (super fast!)
    tb_hit = uia.find_taskbar_app(q)
    if tb_hit and not focus_only:
        return True, f"taskbar:{tb_hit['name']}", tb_hit["rect"]

    # 1.5. Fast Document-first C# UIA FindByName (~50-150 ms, hits Chrome/Edge/Gmail directly without CDP!)
    try:
        from .uia_fast import find_control_fast

        hwnd_fast = target_hwnd
        if not hwnd_fast:
            fg_f = frontmost_window()
            if fg_f and fg_f.pid != os.getpid():
                hwnd_fast = fg_f.hwnd
        if hwnd_fast:
            hit_fast = find_control_fast(hwnd_fast, q, budget_ms=420)
            if hit_fast and hit_fast.get("rect"):
                rect_f = tuple(int(v) for v in hit_fast["rect"])
                lbl_f = str(hit_fast.get("name") or target_name).strip()[:40]
                return True, f"coord:{lbl_f}", rect_f
    except Exception:
        pass

    # 2. Fallback: Python COM UIA scan with self-healing retry
    try:
        import uiautomation as auto  # type: ignore
    except Exception:
        return False, "uia_unavailable", None

    for attempt in range(max(1, retries)):
        hwnd = target_hwnd
        if not hwnd:
            fg = frontmost_window()
            if fg and fg.pid != os.getpid():
                hwnd = fg.hwnd
        if not hwnd:
            wins = list_visible_windows()
            hwnd = wins[0].hwnd if wins else 0
        if not hwnd:
            time.sleep(0.18)
            continue

        try:
            with auto.UIAutomationInitializerInThread():
                root = auto.ControlFromHandle(hwnd)
                if root is None:
                    time.sleep(0.15)
                    continue
                best = None
                best_score = 0
                queue = [(root, 0)]
                deadline = time.monotonic() + 1.0
                types = {
                    "ButtonControl", "EditControl", "TabItemControl", "HyperlinkControl",
                    "MenuItemControl", "ListItemControl", "CheckBoxControl", "RadioButtonControl",
                    "ComboBoxControl", "TreeItemControl",
                }
                while queue and time.monotonic() < deadline:
                    ctrl, depth = queue.pop(0)
                    if depth > 7:
                        continue
                    try:
                        ct = ctrl.ControlTypeName
                        if ct in types:
                            is_pw = False
                            try:
                                is_pw = bool(ctrl.IsPassword)
                            except Exception:
                                pass
                            if not is_pw:
                                name = (ctrl.Name or "").strip().lower()
                                if name:
                                    score = 0
                                    if name == q:
                                        score = 100
                                    elif name.startswith(q):
                                        score = 80
                                    elif q in name:
                                        score = 60
                                    elif all(tok in name for tok in q.split() if len(tok) >= 2):
                                        score = 45
                                    if score > best_score:
                                        best = ctrl
                                        best_score = score
                                        if score == 100:
                                            break
                    except Exception:
                        pass
                    try:
                        for ch in ctrl.GetChildren():
                            queue.append((ch, depth + 1))
                    except Exception:
                        continue

                if best is not None:
                    r = best.BoundingRectangle
                    rect = (int(r.left), int(r.top), int(r.right), int(r.bottom))
                    label = (best.Name or target_name).strip()[:40]
                    if focus_only:
                        best.SetFocus()
                        return True, label, rect
                    try:
                        inv = best.GetInvokePattern()
                        if inv is not None:
                            inv.Invoke()
                            return True, label, rect
                    except Exception:
                        pass
                    try:
                        sel = best.GetSelectionItemPattern()
                        if sel is not None:
                            sel.Select()
                            return True, label, rect
                    except Exception:
                        pass
                    return True, f"coord:{label}", rect
        except Exception:
            pass
        time.sleep(0.22)

    return False, "not_found", None


def pick_model_profile(text: str) -> str:
    """DeskDive Dual-Profile Routing (#3): 'reasoning' for complex tasks, 'fast' for quick actions."""
    low = (text or "").strip().lower()
    reasoning_clues = (
        "explain", "analyze", "compare", "plan", "debug", "refactor", "summarize",
        "write an email", "write a letter", "why ", "how does", "step by step", "code ",
    )
    if len(low) > 75 or any(c in low for c in reasoning_clues):
        return "reasoning"
    return "fast"


def ai_text_with_fallback(prompt: str, max_tokens: int = 260, rotation_mode: str = "failover", profile: str = "fast") -> tuple[str, str]:
    """Call across multi-key pools with Dual-Profile Routing (#3 & #15)."""
    gemini_models = (
        ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-flash-lite-latest")
    )
    # 1. Google Gemini multi-key pool
    for key_id, key_label, g_key in get_keys("gemini", mode=rotation_mode):
        for model in gemini_models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                r = _AI_CLIENT.post(
                    url,
                    params={"key": g_key},
                    json={
                        "contents": [{"parts": [{"text": prompt}]}],
                        "generationConfig": {"temperature": 0.4, "maxOutputTokens": max_tokens},
                    },
                    timeout=18.0,
                )
                if r.status_code == 200:
                    if key_id != "env":
                        key_pool.record_success("gemini", key_id)
                    cands = r.json().get("candidates") or []
                    if cands:
                        parts = (cands[0].get("content") or {}).get("parts") or []
                        txt = " ".join(p.get("text", "") for p in parts).strip()
                        if txt:
                            return txt, f"{model} ({key_label})"
                if r.status_code == 429:
                    if key_id != "env":
                        key_pool.record_rate_limit("gemini", key_id, cooldown_s=90)
                    break
                if r.status_code in (401, 403):
                    if key_id != "env":
                        key_pool.record_invalid("gemini", key_id)
                    break
            except Exception:
                continue

    # 2. NVIDIA Nemotron (NIM) multi-key pool
    for key_id, key_label, n_key in get_keys("nvidia", mode=rotation_mode):
        for model in ("nvidia/nemotron-3-super-120b-a12b", "nvidia/llama-3.1-nemotron-nano-vl-8b-v1"):
            try:
                r = _AI_CLIENT.post(
                    f"{NVIDIA_NIM_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {n_key}"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": prompt}],
                        "max_tokens": max_tokens,
                    },
                    timeout=20.0,
                )
                if r.status_code == 200:
                    if key_id != "env":
                        key_pool.record_success("nvidia", key_id)
                    choices = r.json().get("choices") or []
                    if choices:
                        txt = str((choices[0].get("message") or {}).get("content", "")).strip()
                        if txt:
                            return txt, f"{model.split('/')[-1]} ({key_label})"
                if r.status_code == 429:
                    if key_id != "env":
                        key_pool.record_rate_limit("nvidia", key_id, cooldown_s=90)
                    break
                if r.status_code in (401, 403):
                    if key_id != "env":
                        key_pool.record_invalid("nvidia", key_id)
                    break
            except Exception:
                continue

    # 3. OpenRouter multi-key pool
    for key_id, key_label, or_key in get_keys("openrouter", mode=rotation_mode):
        try:
            r = _AI_CLIENT.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {or_key}"},
                json={
                    "model": "openrouter/free",
                    "messages": [{"role": "user", "content": prompt}],
                    "max_tokens": max_tokens,
                },
                timeout=20.0,
            )
            if r.status_code == 200:
                if key_id != "env":
                    key_pool.record_success("openrouter", key_id)
                choices = r.json().get("choices") or []
                if choices:
                    txt = str((choices[0].get("message") or {}).get("content", "")).strip()
                    if txt:
                        return txt, f"openrouter/free ({key_label})"
            if r.status_code == 429 and key_id != "env":
                key_pool.record_rate_limit("openrouter", key_id, cooldown_s=90)
            elif r.status_code in (401, 403) and key_id != "env":
                key_pool.record_invalid("openrouter", key_id)
        except Exception:
            continue

    return "", "No free AI key answered (check Gemini / NVIDIA / OpenRouter pools)."


def ai_vision_with_fallback(prompt: str, max_tokens: int = 400, rotation_mode: str = "failover") -> tuple[str, str]:
    """Capture current screen (blacking out password managers) and rotate Gemini -> NVIDIA VL -> OpenRouter."""
    import base64
    from io import BytesIO
    import mss
    from PIL import Image
    from .win_platform import blackout_rects, list_visible_windows, password_manager_rects

    fg_cap = frontmost_window()
    x, y, w, h = monitor_rect_for_window(fg_cap.hwnd) if fg_cap and fg_cap.hwnd else primary_screen_rect()
    mss_cls = getattr(mss, "MSS", mss.mss)
    with mss_cls() as sct:
        raw = sct.grab({"left": x, "top": y, "width": w, "height": h})
        img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    pw_rects = password_manager_rects(list_visible_windows())
    if pw_rects:
        blackout_rects(img, pw_rects, origin_x=x, origin_y=y)
    if img.width > 1024:
        nh = max(1, int(round(img.height * 1024 / img.width)))
        img = img.resize((1024, nh), Image.Resampling.BILINEAR)
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=68)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")

    # 1. Gemini multi-key pool
    for key_id, key_label, g_key in get_keys("gemini", mode=rotation_mode):
        for model in ("gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-flash-lite-latest"):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                r = _AI_CLIENT.post(
                    url,
                    params={"key": g_key},
                    json={
                        "contents": [{
                            "parts": [
                                {"text": prompt},
                                {"inline_data": {"mime_type": "image/jpeg", "data": b64}},
                            ]
                        }],
                        "generationConfig": {"temperature": 0.2, "maxOutputTokens": max_tokens},
                    },
                    timeout=14.0,
                )
                if r.status_code == 200:
                    if key_id != "env":
                        key_pool.record_success("gemini", key_id)
                    cands = r.json().get("candidates") or []
                    if cands:
                        parts = (cands[0].get("content") or {}).get("parts") or []
                        txt = " ".join(p.get("text", "") for p in parts).strip()
                        if txt:
                            return txt, f"{model} ({key_label})"
                if r.status_code == 429:
                    if key_id != "env":
                        key_pool.record_rate_limit("gemini", key_id, cooldown_s=90)
                    break
                if r.status_code in (401, 403):
                    if key_id != "env":
                        key_pool.record_invalid("gemini", key_id)
                    break
            except Exception:
                continue

    # 2. NVIDIA Nemotron VL multi-key pool
    for key_id, key_label, n_key in get_keys("nvidia", mode=rotation_mode):
        for model in ("nvidia/llama-3.1-nemotron-nano-vl-8b-v1", "nvidia/nemotron-nano-12b-v2-vl"):
            try:
                r = _AI_CLIENT.post(
                    f"{NVIDIA_NIM_BASE_URL}/chat/completions",
                    headers={"Authorization": f"Bearer {n_key}"},
                    json={
                        "model": model,
                        "messages": [{
                            "role": "user",
                            "content": [
                                {"type": "text", "text": prompt},
                                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                            ],
                        }],
                        "max_tokens": max_tokens,
                    },
                    timeout=22.0,
                )
                if r.status_code == 200:
                    if key_id != "env":
                        key_pool.record_success("nvidia", key_id)
                    choices = r.json().get("choices") or []
                    if choices:
                        txt = str((choices[0].get("message") or {}).get("content", "")).strip()
                        if txt:
                            return txt, f"{model.split('/')[-1]} ({key_label})"
                if r.status_code == 429:
                    if key_id != "env":
                        key_pool.record_rate_limit("nvidia", key_id, cooldown_s=90)
                    break
                if r.status_code in (401, 403):
                    if key_id != "env":
                        key_pool.record_invalid("nvidia", key_id)
                    break
            except Exception:
                continue

    # 3. OpenRouter multi-key pool
    for key_id, key_label, or_key in get_keys("openrouter", mode=rotation_mode):
        try:
            r = _AI_CLIENT.post(
                "https://openrouter.ai/api/v1/chat/completions",
                headers={"Authorization": f"Bearer {or_key}"},
                json={
                    "model": "openrouter/free",
                    "messages": [{
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                        ],
                    }],
                    "max_tokens": max_tokens,
                },
                timeout=22.0,
            )
            if r.status_code == 200:
                if key_id != "env":
                    key_pool.record_success("openrouter", key_id)
                choices = r.json().get("choices") or []
                if choices:
                    txt = str((choices[0].get("message") or {}).get("content", "")).strip()
                    if txt:
                        return txt, f"openrouter/free ({key_label})"
            if r.status_code == 429 and key_id != "env":
                key_pool.record_rate_limit("openrouter", key_id, cooldown_s=90)
            elif r.status_code in (401, 403) and key_id != "env":
                key_pool.record_invalid("openrouter", key_id)
        except Exception:
            continue
    return "", "No free vision key answered (check Gemini / NVIDIA / OpenRouter pools)."


def try_smart_local_action(
    text: str,
    mode: str,
    uia: UIABackend,
    drive: DriveInput,
    last_user_hwnd: int,
    clipboard_last_url: Optional[str],
    clipboard_latest: str,
    on_say: Callable[[str], None],
    on_overlay: Callable[[dict[str, Any]], None],
) -> tuple[bool, str]:
    """Execute zero-API smart commands across Media, System, Browser, VS Code, Explorer & UIA clicker.
    Returns (handled, summary)."""
    raw = (text or "").strip()
    low = raw.lower().rstrip("?.!")

    # ---------- Media & Audio (#13) ----------
    if low in ("mute", "unmute", "mute audio", "toggle mute"):
        _tap_vk(VK_VOLUME_MUTE)
        return True, "Toggled mute"
    if low in ("volume up", "louder", "turn up volume", "increase volume"):
        _tap_vk(VK_VOLUME_UP, 5)
        return True, "Volume up"
    if low in ("volume down", "quieter", "turn down volume", "decrease volume"):
        _tap_vk(VK_VOLUME_DOWN, 5)
        return True, "Volume down"
    m_vol = re.match(r"^(?:set\s+)?volume\s+(?:to\s+)?(\d{1,3})\s*%?$", low)
    if m_vol:
        pct = int(m_vol.group(1))
        _set_volume_percent(pct)
        return True, f"Volume set to ~{min(100, pct)}%"
    if low in ("pause", "pause video", "pause music", "play", "resume", "play pause", "play/pause"):
        _tap_vk(VK_MEDIA_PLAY_PAUSE)
        return True, "Toggled play/pause"
    if low in ("next track", "next song", "skip", "skip track"):
        _tap_vk(VK_MEDIA_NEXT_TRACK)
        return True, "Next track"
    if low in ("previous track", "previous song", "prev track"):
        _tap_vk(VK_MEDIA_PREV_TRACK)
        return True, "Previous track"

    # ---------- Brightness (#13) ----------
    if low in ("brightness up", "brighter", "increase brightness"):
        return True, "Brightness +15%" if _set_brightness(15) else "Brightness control unsupported on this display"
    if low in ("brightness down", "dimmer", "decrease brightness"):
        return True, "Brightness −15%" if _set_brightness(-15) else "Brightness control unsupported on this display"

    # ---------- System & Window Control (#6) ----------
    if low in ("take a screenshot", "take screenshot", "screenshot", "capture screen"):
        path = take_screenshot_to_desktop()
        return True, f"Saved screenshot → {path.name}"
    if low in ("lock pc", "lock computer", "lock screen", "lock windows"):
        ctypes.windll.user32.LockWorkStation()
        return True, "Locked PC"
    if low in ("show desktop", "minimize all"):
        drive.press("win+d")
        return True, "Toggled desktop"
    if low in ("minimize window", "minimize"):
        drive.press("win+down")
        return True, "Minimized window"
    if low in ("maximize window", "maximize"):
        drive.press("win+up")
        return True, "Maximized window"

    # ---------- Folders (#6 & #12) ----------
    folder_map = {
        "downloads": "Downloads",
        "documents": "Documents",
        "desktop": "Desktop",
        "pictures": "Pictures",
    }
    for fname, real in folder_map.items():
        if low in (f"open {fname}", f"open {fname} folder", f"show {fname}"):
            os.startfile(str(Path.home() / real))  # type: ignore[attr-defined]
            return True, f"Opened {real} folder"

    # ---------- URL & Web Search (#13) ----------
    m_search = re.match(r"^search\s+(google|youtube|web|bing)\s+for\s+(.+)$", raw, re.I)
    if m_search:
        site, query = m_search.group(1).lower(), m_search.group(2).strip()
        q_enc = urllib.parse.quote_plus(query)
        url = (
            f"https://www.youtube.com/results?search_query={q_enc}"
            if site == "youtube"
            else f"https://www.google.com/search?q={q_enc}"
        )
        webbrowser.open(url)
        return True, f"Searched {site.title()} for '{query}'"

    m_url = re.match(r"^open\s+((?:https?://)?[a-z0-9-]+(?:\.[a-z0-9-]+)+(?:/\S*)?)$", raw, re.I)
    if m_url:
        u = m_url.group(1)
        if not u.lower().startswith(("http://", "https://")):
            u = "https://" + u
        webbrowser.open(u)
        return True, f"Opened {u}"

    # ---------- Switch to App (#6) ----------
    m_sw = re.match(r"^(?:switch to|focus|go to)\s+(.+)$", raw, re.I)
    if m_sw:
        target = m_sw.group(1).strip(" ?.!'\"")
        wins = find_target_windows(target)
        if wins:
            focus_window(wins[0].hwnd)
            return True, f"Switched to {wins[0].title[:36]}"
        launched, info = launch_windows_app(target)
        if launched:
            return True, f"Opened {info}"

    # ---------- App-Specific Power Modes (#12) ----------
    fg = frontmost_window()
    fg_exe = (fg.exe if fg else "").lower()
    is_browser = any(b in fg_exe for b in ("msedge", "chrome", "brave", "firefox"))
    is_vscode = "code.exe" in fg_exe

    if low in ("new tab", "open new tab", "open a new tab"):
        drive.press("ctrl+t")
        return True, "New tab"
    if low in ("close tab", "close this tab"):
        drive.press("ctrl+w")
        return True, "Closed tab"
    if low in ("reopen tab", "restore tab"):
        drive.press("ctrl+shift+t")
        return True, "Reopened last tab"
    if low in ("reload", "refresh", "refresh page", "reload page"):
        drive.press("ctrl+r")
        return True, "Reloaded page"
    if is_browser:
        if low in ("address bar", "focus address bar", "url bar"):
            drive.press("ctrl+l")
            return True, "Focused address bar"
        if low in ("go back", "back"):
            drive.press("alt+left")
            return True, "Back"
        if low in ("go forward", "forward"):
            drive.press("alt+right")
            return True, "Forward"
        if low in ("bookmarks", "show bookmarks"):
            drive.press("ctrl+shift+b")
            return True, "Toggled bookmarks"
    if is_vscode:
        if low in ("run terminal", "open terminal", "toggle terminal"):
            drive.press("ctrl+`")
            return True, "Toggled VS Code terminal"
        if low in ("format file", "format document", "format"):
            drive.press("shift+alt+f")
            return True, "Formatted document"
        if low in ("command palette", "open command palette"):
            drive.press("ctrl+shift+p")
            return True, "Opened Command Palette"
        if low in ("save file", "save"):
            drive.press("ctrl+s")
            return True, "Saved file"

    # ---------- Clipboard Smart Actions (#8) ----------
    if low in ("paste last link", "paste link", "paste url"):
        if clipboard_last_url:
            if last_user_hwnd:
                focus_window(last_user_hwnd)
                time.sleep(0.15)
            drive.type_text(clipboard_last_url)
            return True, f"Pasted link ({clipboard_last_url[:40]})"
        return True, "No link found in clipboard history yet"

    if low in ("copy selected", "copy this"):
        if last_user_hwnd:
            focus_window(last_user_hwnd)
            time.sleep(0.1)
        drive.press("ctrl+c")
        return True, "Copied selection"

    # ---------- AI Clipboard / Page Helpers (#6 & #8 with Fallback Chain #15) ----------
    if low in ("fix grammar in what i selected", "fix grammar", "proofread"):
        if last_user_hwnd:
            focus_window(last_user_hwnd)
            time.sleep(0.1)
        drive.press("ctrl+c")
        time.sleep(0.2)
        src = clipboard_latest
        if not src:
            return True, "Nothing copied to fix"
        fixed, model = ai_text_with_fallback(
            f"Fix grammar, spelling, and clarity. Return ONLY the corrected text:\n\n{src}"
        )
        if fixed:
            drive.type_text(fixed)
            return True, f"Fixed grammar ({model})"
        return True, model

    if low in ("summarize what i copied", "summarize clipboard", "summarize this"):
        if not clipboard_latest:
            return True, "Clipboard is empty"
        ans, model = ai_text_with_fallback(
            f"Summarize the following concisely in 2-3 bullet points:\n\n{clipboard_latest[:3500]}"
        )
        if ans:
            on_say(ans)
            return True, f"Summarized ({model})"
        return True, model

    if low in ("write a polite reply to this", "write a polite reply", "draft reply"):
        if not clipboard_latest:
            return True, "Copy the message first, then ask again"
        ans, model = ai_text_with_fallback(
            f"Write a short, polite, clear reply to this message. Return ONLY the reply:\n\n{clipboard_latest[:3000]}"
        )
        if ans:
            if last_user_hwnd and mode == "drive":
                focus_window(last_user_hwnd)
                time.sleep(0.15)
                drive.type_text(ans)
            else:
                on_say(ans)
            return True, f"Drafted reply ({model})"
        return True, model

    # ---------- Screen OCR / Translate / Explain (#18) ----------
    if low in ("read text on screen", "read screen", "ocr screen", "copy text on screen", "copy that error code"):
        ans, model = ai_vision_with_fallback(
            "Extract all clearly visible text (especially errors or main content) from this screenshot. Return plain text only."
        )
        if ans:
            try:
                from PySide6.QtWidgets import QApplication
                QApplication.clipboard().setText(ans)
            except Exception:
                pass
            on_say(ans[:400])
            return True, f"Read screen text & copied ({model})"
        return True, model

    m_tr = re.match(r"^translate\s+(?:what'?s\s+on\s+)?screen\s+(?:to|into)\s+([a-zA-Z]+)$", low)
    if m_tr:
        lang = m_tr.group(1).title()
        ans, model = ai_vision_with_fallback(
            f"Read the main visible text on this screenshot and translate it cleanly into {lang}. Return ONLY the {lang} translation."
        )
        if ans:
            on_say(ans[:450])
            return True, f"Translated screen to {lang} ({model})"
        return True, model

    # ---------- Universal Zero-API UI Automation Clicker (#4) ----------
    m_click = re.match(r"^(?:click|press|tap|focus)\s+(?:on\s+)?(?:the\s+)?(.+?)(?:\s+button|\s+tab|\s+link)?$", raw, re.I)
    if m_click and mode in ("drive", "guide", "dry-run"):
        target = m_click.group(1).strip(" ?.!'\"")
        # Avoid intercepting shortcut names like "press ctrl+t"
        if "+" not in target and not re.match(r"^\d+\s+\d+$", target):
            focus_only = raw.lower().startswith("focus ")
            ok, label, rect = universal_uia_click(uia, target, target_hwnd=last_user_hwnd, focus_only=focus_only, retries=2)
            if ok and rect:
                cx, cy = (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2
                if mode == "drive":
                    if not label.startswith("coord:") and not label.startswith("taskbar:"):
                        # Already invoked via UIA!
                        on_overlay({"kind": "highlight", "rect": rect, "label": label, "color": "#34C77B", "ttl_ms": 1800})
                        return True, f"Clicked '{label}' via UIA (0 API calls)"
                    drive.click(cx, cy)
                    on_overlay({"kind": "highlight", "rect": rect, "label": label.split(":", 1)[-1], "color": "#34C77B", "ttl_ms": 1800})
                    return True, f"Clicked '{label.split(':', 1)[-1]}' (0 API calls)"
                # Dry-run / Guide: draw direct arrow + precision reticle straight to the real element!
                mx, my, mw, mh = monitor_rect_for_window(last_user_hwnd) if last_user_hwnd else primary_screen_rect()
                clean_lbl = label.split(":", 1)[-1]
                on_overlay({"kind": "clear"})
                on_overlay({"kind": "highlight", "rect": rect, "label": clean_lbl, "color": "#38BDF8", "ttl_ms": 7000})
                on_overlay({"kind": "reticle", "x": cx, "y": cy, "color": "#38BDF8", "ttl_ms": 7000})
                on_overlay({"kind": "arrow", "x1": mx + mw // 2, "y1": my + mh // 2, "x2": cx, "y2": max(10, rect[1] - 4), "label": f"Click {clean_lbl}", "color": "#38BDF8", "ttl_ms": 7000})
                on_overlay({"kind": "move_companion", "x": cx, "y": cy, "label": clean_lbl, "ghost": (mode == "dry-run")})
                return True, f"Pointed to '{clean_lbl}' (0 API calls)"

    return False, ""
