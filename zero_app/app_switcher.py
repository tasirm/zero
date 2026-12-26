"""Focus already-open windows instead of spawning duplicates, and verify launched apps arrived.

Inspired by jiwa/app/desktop-state.js + open-check.js:
- Recognizes Windows shared-host apps (ApplicationFrameHost.exe: Calculator, Settings, WhatsApp).
- Recognizes browser tabs by title endings (e.g. ' - YouTube', ' - Google Search').
- Polls frontmost_window() after launching to confirm the expected executable came forward.
"""

from __future__ import annotations

import re
import time
from typing import Any, Callable, Optional

from .win_platform import WindowInfo, focus_window, frontmost_window, launch_windows_app, list_visible_windows

_APP_EXES: dict[str, tuple[str, ...]] = {
    "chrome": ("chrome.exe",),
    "google chrome": ("chrome.exe",),
    "edge": ("msedge.exe",),
    "microsoft edge": ("msedge.exe",),
    "brave": ("brave.exe",),
    "firefox": ("firefox.exe",),
    "notepad": ("notepad.exe",),
    "notes": ("notepad.exe",),
    "calculator": ("calculatorapp.exe", "calc.exe"),
    "calc": ("calculatorapp.exe", "calc.exe"),
    "explorer": ("explorer.exe",),
    "files": ("explorer.exe",),
    "file explorer": ("explorer.exe",),
    "vscode": ("code.exe",),
    "vs code": ("code.exe",),
    "word": ("winword.exe",),
    "excel": ("excel.exe",),
    "powerpoint": ("powerpnt.exe",),
    "paint": ("mspaint.exe", "paint.exe"),
    "terminal": ("windowsterminal.exe",),
    "powershell": ("powershell.exe", "windowsterminal.exe"),
    "cmd": ("cmd.exe", "windowsterminal.exe"),
    "task manager": ("taskmgr.exe",),
    "spotify": ("spotify.exe",),
    "slack": ("slack.exe",),
    "vlc": ("vlc.exe",),
    "settings": ("systemsettings.exe",),
    "whatsapp": ("whatsapp.exe",),
}
_HOST_TITLE_RES: dict[str, re.Pattern[str]] = {
    "calculator": re.compile(r"^(?:calculator|कैलकुलेटर)$", re.I),
    "calc": re.compile(r"^(?:calculator|कैलकुलेटर)$", re.I),
    "settings": re.compile(r"^settings$", re.I),
    "camera": re.compile(r"^camera$", re.I),
    "whatsapp": re.compile(r"whatsapp", re.I),
    "teams": re.compile(r"teams", re.I),
}
_SHARED_HOSTS = frozenset({"applicationframehost.exe", "explorer.exe"})
_BROWSER_EXES = frozenset({"chrome.exe", "msedge.exe", "brave.exe", "firefox.exe"})
_SITE_ENDINGS = {
    "youtube": re.compile(r"(?:[-–—]\s*youtube|^youtube)$", re.I),
    "gmail": re.compile(r"(?:[-–—]\s*gmail|^gmail|mail\.google\.com)$", re.I),
    "google": re.compile(r"(?:[-–—]\s*google search|^google)$", re.I),
    "github": re.compile(r"(?:[-–—]\s*github|^github)$", re.I),
}


def find_existing_app_window(windows: list[WindowInfo], query: str) -> Optional[WindowInfo]:
    """Return an already-open matching window (front-first), or None if not running."""
    q = (query or "").strip().strip('"').strip("'").lower()
    if not q:
        return None
    # Skip explicit drive letters / folder paths (let Explorer open the requested folder directly!)
    if re.match(r"^(?:local\s+)?(?:disk|drive)\s+[a-z]\b|^[a-z]:\\?$", q):
        return None

    # 1. Browser tab title check (e.g. "open youtube")
    for site_key, pat in _SITE_ENDINGS.items():
        if q == site_key or q.endswith(f"www.{site_key}.com"):
            for w in windows:
                if (w.exe or "").lower() in _BROWSER_EXES:
                    clean_t = re.sub(r"\s*[-–—]\s*(?:google chrome|microsoft edge|brave|mozilla firefox)$", "", w.title, flags=re.I).strip()
                    if pat.search(clean_t):
                        return w

    want_exes = _APP_EXES.get(q, ())
    title_re = _HOST_TITLE_RES.get(q)
    for w in windows:
        exe = (w.exe or "").lower()
        if want_exes and exe in want_exes and exe not in _SHARED_HOSTS:
            return w
        if title_re and exe == "applicationframehost.exe" and title_re.search(w.title or ""):
            return w
        if q in ("cmd", "command prompt") and exe == "windowsterminal.exe" and "command prompt" in (w.title or "").lower():
            return w
        if q == "powershell" and exe == "windowsterminal.exe" and "powershell" in (w.title or "").lower():
            return w

    # Exact clean exe stem fallback for other installed desktop apps (only if unambiguous)
    if len(q) >= 4:
        matches = [
            w for w in windows
            if (w.exe or "").lower() not in _SHARED_HOSTS
            and ((w.exe or "").lower().removesuffix(".exe") == q or (w.title or "").strip().lower() == q)
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def verify_app_opened(
    query: str,
    before_hwnd: int = 0,
    timeout_s: float = 2.0,
    poll_s: float = 0.08,
    front_fn: Callable[[], Optional[WindowInfo]] = frontmost_window,
) -> Optional[bool]:
    """Poll foreground window after launch. Returns True if expected exe arrived, False if wrong app, None if unknown."""
    q = (query or "").strip().lower()
    want_exes = _APP_EXES.get(q)
    if not want_exes:
        return None
    deadline = time.monotonic() + timeout_s
    saw_other = False
    while time.monotonic() < deadline:
        fg = front_fn()
        if fg is not None:
            exe = (fg.exe or "").lower()
            if exe in want_exes:
                return True
            if fg.hwnd and fg.hwnd != before_hwnd and exe not in _SHARED_HOSTS:
                saw_other = True
        time.sleep(poll_s)
    return False if saw_other else None


def switch_or_launch_app(
    query: str,
    verify_launch: bool = True,
) -> tuple[bool, str, str]:
    """Focus already-open window (including minimized ones!) when present; otherwise launch & verify.

    Returns (ok, display_info, action_kind['switched'|'launched'|'error']).
    """
    wins = list_visible_windows(include_minimized=True)
    existing = find_existing_app_window(wins, query)
    if existing is not None:
        focus_window(existing.hwnd)
        return True, f"{existing.exe.removesuffix('.exe')} (switched to open window)", "switched"

    fg_before = frontmost_window()
    before_hwnd = fg_before.hwnd if fg_before else 0
    ok, info = launch_windows_app(query)
    if not ok:
        return False, info, "error"
    if verify_launch:
        ver = verify_app_opened(query, before_hwnd=before_hwnd, timeout_s=0.75, poll_s=0.06)
        if ver is False:
            return True, f"{info} (opened — check foreground)", "launched"
    return True, info, "launched"
