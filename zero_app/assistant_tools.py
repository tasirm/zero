"""Everyday automation tools (#16, #17, #19, #20, #23, #24):
- Voice Notes, Timers & Reminders (#16)
- Smart File Finder & Downloads Organizer with Undo (#17)
- Window Tiling & Saved Workspaces (#19)
- Battery, RAM & Performance Guard (#20)
- Command Undo / Rollback Journal (#23)
- Custom Voice Aliases & Shortcuts (#24)
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .config import CONFIG_DIR
from .win_platform import find_target_windows, list_visible_windows, monitor_rect_for_window, primary_screen_rect

NOTES_FILE = CONFIG_DIR / "notes.json"
WORKSPACES_FILE = CONFIG_DIR / "workspaces.json"
ALIASES_FILE = CONFIG_DIR / "aliases.json"
ORGANIZE_UNDO_FILE = CONFIG_DIR / "downloads_undo.json"

_FILE_CATEGORIES: dict[str, set[str]] = {
    "Images": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico"},
    "PDFs": {".pdf"},
    "Documents": {".doc", ".docx", ".txt", ".rtf", ".odt", ".md", ".xls", ".xlsx", ".csv", ".ppt", ".pptx"},
    "Archives": {".zip", ".rar", ".7z", ".tar", ".gz"},
    "Installers": {".exe", ".msi", ".msix", ".bat"},
    "Videos": {".mp4", ".mkv", ".avi", ".mov", ".webm"},
    "Audio": {".mp3", ".wav", ".flac", ".m4a", ".ogg"},
}


# ---------------- #16 Notes, Reminders & Timers ----------------

class NotesAndTimers:
    def __init__(self, path: Path = NOTES_FILE) -> None:
        self.path = path
        self._timers: list[threading.Timer] = []
        self._lock = threading.Lock()

    def _load_notes(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_notes(self, notes: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(notes[-200:], indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.path)

    def add_note(self, text: str) -> dict[str, Any]:
        entry = {"ts": time.time(), "text": (text or "").strip()[:500]}
        notes = self._load_notes()
        notes.append(entry)
        self._save_notes(notes)
        return entry

    def list_notes(self, limit: int = 10) -> list[dict[str, Any]]:
        return list(reversed(self._load_notes()[-limit:]))

    def set_timer(self, seconds: float, label: str, on_fire: Callable[[str], None]) -> str:
        secs = max(1.0, min(86400.0, float(seconds)))
        msg = label.strip() if label.strip() else "Timer finished!"

        def _fire():
            _windows_toast("Zero Reminder", msg)
            on_fire(msg)

        t = threading.Timer(secs, _fire)
        t.daemon = True
        with self._lock:
            self._timers.append(t)
        t.start()
        if secs >= 3600:
            return f"{secs / 3600:.1f}h"
        if secs >= 60:
            return f"{secs / 60:.0f}m" if secs % 60 == 0 else f"{secs / 60:.1f}m"
        return f"{int(secs)}s"

    def cancel_all_timers(self) -> None:
        with self._lock:
            for t in self._timers:
                t.cancel()
            self._timers.clear()


def _windows_toast(title: str, body: str) -> None:
    """Show a native Windows notification banner without extra dependencies."""
    t_esc = title.replace("'", "''")
    b_esc = body.replace("'", "''")
    ps = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "$tpl = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02); "
        "$txt = $tpl.GetElementsByTagName('text'); "
        f"$txt.Item(0).AppendChild($tpl.CreateTextNode('{t_esc}')) > $null; "
        f"$txt.Item(1).AppendChild($tpl.CreateTextNode('{b_esc}')) > $null; "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($tpl); "
        "[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('Zero').Show($toast)"
    )
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception:
        pass


# ---------------- #17 Smart File Finder & Downloads Organizer ----------------

def find_latest_file(ext: str = "", query: str = "", max_age_days: int = 30) -> Optional[Path]:
    """Search Downloads, Documents, and Desktop for the most recent matching file."""
    home = Path.home()
    roots = [home / "Downloads", home / "Desktop", home / "Documents"]
    ext_norm = ext.lower().lstrip(".")
    q_norm = query.lower().strip()
    cutoff = time.time() - max_age_days * 86400
    best: Optional[tuple[float, Path]] = None

    for root in roots:
        if not root.exists():
            continue
        try:
            for item in root.iterdir():
                if not item.is_file():
                    continue
                if ext_norm and item.suffix.lower().lstrip(".") != ext_norm:
                    continue
                if q_norm and q_norm not in item.name.lower():
                    continue
                mt = item.stat().st_mtime
                if mt < cutoff:
                    continue
                if best is None or mt > best[0]:
                    best = (mt, item)
        except Exception:
            continue
    return best[1] if best else None


def organize_downloads(undo_file: Path = ORGANIZE_UNDO_FILE) -> tuple[int, str]:
    """Organize top-level files in Downloads into typed folders with full undo log."""
    dl = Path.home() / "Downloads"
    if not dl.exists():
        return 0, "Downloads folder not found"
    moved: list[dict[str, str]] = []
    for item in list(dl.iterdir()):
        if not item.is_file():
            continue
        ext = item.suffix.lower()
        dest_cat = "Other"
        for cat, exts in _FILE_CATEGORIES.items():
            if ext in exts:
                dest_cat = cat
                break
        dest_dir = dl / dest_cat
        dest_dir.mkdir(exist_ok=True)
        target = dest_dir / item.name
        if target.exists():
            target = dest_dir / f"{item.stem}_{int(time.time())}{item.suffix}"
        try:
            shutil.move(str(item), str(target))
            moved.append({"from": str(item), "to": str(target)})
        except Exception:
            continue
    if moved:
        undo_file.parent.mkdir(parents=True, exist_ok=True)
        undo_file.write_text(json.dumps(moved, indent=2), encoding="utf-8")
    return len(moved), f"Organized {len(moved)} files in Downloads (say 'undo organize' to revert)"


def undo_organize_downloads(undo_file: Path = ORGANIZE_UNDO_FILE) -> tuple[int, str]:
    if not undo_file.exists():
        return 0, "Nothing to undo in Downloads"
    try:
        moved = json.loads(undo_file.read_text(encoding="utf-8"))
    except Exception:
        return 0, "Undo log unreadable"
    restored = 0
    for rec in reversed(moved):
        src, dst = Path(rec.get("to", "")), Path(rec.get("from", ""))
        if src.exists() and not dst.exists():
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
                restored += 1
            except Exception:
                continue
    undo_file.unlink(missing_ok=True)
    return restored, f"Restored {restored} files back to Downloads"


# ---------------- #19 Window Tiling & Saved Workspaces ----------------

def snap_window(hwnd: int, position: str) -> bool:
    if not hwnd or os.name != "nt":
        return False
    x, y, w, h = monitor_rect_for_window(hwnd, work_area=True)
    usable_h = max(200, h)  # rcWork already excludes taskbar height!
    SW_RESTORE = 9
    SW_MAXIMIZE = 3
    user32 = ctypes.windll.user32
    pos = position.lower().strip()
    if pos in ("max", "maximize", "full"):
        user32.ShowWindow(hwnd, SW_MAXIMIZE)
        return True
    user32.ShowWindow(hwnd, SW_RESTORE)
    rects = {
        "left": (x, y, w // 2, usable_h),
        "right": (x + w // 2, y, w // 2, usable_h),
        "top": (x, y, w, usable_h // 2),
        "bottom": (x, y + usable_h // 2, w, usable_h // 2),
        "center": (x + w // 6, y + usable_h // 8, (w * 2) // 3, (usable_h * 3) // 4),
    }
    rx, ry, rw, rh = rects.get(pos, rects["center"])
    return bool(user32.MoveWindow(hwnd, int(rx), int(ry), int(rw), int(rh), True))


def split_two_apps(left_app: str, right_app: str) -> tuple[bool, str]:
    lw = find_target_windows(left_app)
    rw = find_target_windows(right_app)
    did: list[str] = []
    if lw:
        snap_window(lw[0].hwnd, "left")
        did.append(f"{left_app} left")
    if rw:
        snap_window(rw[0].hwnd, "right")
        did.append(f"{right_app} right")
    if not did:
        return False, f"Neither {left_app} nor {right_app} is currently open"
    return True, "Tiled " + " & ".join(did)


class WorkspaceStore:
    def __init__(self, path: Path = WORKSPACES_FILE) -> None:
        self.path = path

    def _load(self) -> dict[str, list[dict[str, Any]]]:
        if not self.path.exists():
            return {}
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def save_current(self, name: str) -> tuple[str, int]:
        key = " ".join(name.strip().lower().split())[:40]
        wins = list_visible_windows()
        layout = [
            {"exe": w.exe, "title": w.title[:50], "rect": list(w.rect)}
            for w in wins[:8]
            if w.exe
        ]
        data = self._load()
        data[key] = layout
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return key, len(layout)

    def restore(self, name: str) -> tuple[bool, str]:
        key = " ".join(name.strip().lower().split())[:40]
        data = self._load()
        layout = data.get(key)
        if not layout:
            return False, f'Workspace "{name}" not found'
        placed = 0
        user32 = ctypes.windll.user32
        for item in layout:
            exe = item.get("exe", "")
            l, t, r, b = item.get("rect", [0, 0, 800, 600])
            wins = find_target_windows(exe)
            if wins:
                user32.ShowWindow(wins[0].hwnd, 9)
                user32.MoveWindow(wins[0].hwnd, int(l), int(t), max(200, int(r - l)), max(150, int(b - t)), True)
                placed += 1
        return placed > 0, f'Restored "{key}" ({placed} windows positioned)'


# ---------------- #20 Battery, RAM & Performance Guard ----------------

class _MEMORYSTATUSEX(ctypes.Structure):
    _fields_ = [
        ("dwLength", wt.DWORD),
        ("dwMemoryLoad", wt.DWORD),
        ("ullTotalPhys", ctypes.c_ulonglong),
        ("ullAvailPhys", ctypes.c_ulonglong),
        ("ullTotalPageFile", ctypes.c_ulonglong),
        ("ullAvailPageFile", ctypes.c_ulonglong),
        ("ullTotalVirtual", ctypes.c_ulonglong),
        ("ullAvailVirtual", ctypes.c_ulonglong),
        ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
    ]


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", wt.BYTE),
        ("BatteryFlag", wt.BYTE),
        ("BatteryLifePercent", wt.BYTE),
        ("SystemStatusFlag", wt.BYTE),
        ("BatteryLifeTime", wt.DWORD),
        ("BatteryFullLifeTime", wt.DWORD),
    ]


def battery_info() -> dict[str, Any]:
    st = _SYSTEM_POWER_STATUS()
    if os.name == "nt" and ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
        pct = int(st.BatteryLifePercent)
        plugged = st.ACLineStatus == 1
        has_bat = st.BatteryFlag != 128 and pct <= 100
        return {"has_battery": has_bat, "percent": pct if has_bat else 100, "plugged_in": plugged}
    return {"has_battery": False, "percent": 100, "plugged_in": True}


def ram_info() -> dict[str, Any]:
    ms = _MEMORYSTATUSEX()
    ms.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
    if os.name == "nt" and ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
        total_gb = ms.ullTotalPhys / (1024 ** 3)
        avail_gb = ms.ullAvailPhys / (1024 ** 3)
        return {"used_pct": int(ms.dwMemoryLoad), "used_gb": round(total_gb - avail_gb, 1), "total_gb": round(total_gb, 1)}
    return {"used_pct": 0, "used_gb": 0.0, "total_gb": 0.0}


def system_health_summary() -> str:
    b = battery_info()
    r = ram_info()
    bat_str = f"Battery: {b['percent']}% ({'charging' if b['plugged_in'] else 'on battery'})" if b["has_battery"] else "Power: Desktop / AC"
    return f"{bat_str}  ·  RAM: {r['used_gb']}/{r['total_gb']} GB ({r['used_pct']}% used)"


def top_memory_apps(limit: int = 4) -> str:
    ps = (
        "Get-Process | Sort-Object WorkingSet64 -Descending | "
        f"Select-Object -First {int(limit)} Name, @{{N='MB';E={{[math]::Round($_.WorkingSet64/1MB)}}}} | "
        "ForEach-Object { \"$($_.Name): $($_.MB) MB\" }"
    )
    try:
        r = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, text=True, timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
        return "Top RAM apps: " + ", ".join(lines) if lines else system_health_summary()
    except Exception:
        return system_health_summary()


# ---------------- #23 Command Undo / Rollback Journal ----------------

class UndoJournal:
    def __init__(self, max_entries: int = 30) -> None:
        self._stack: list[tuple[str, Callable[[], str]]] = []
        self._max = max_entries

    def push(self, label: str, undo_fn: Callable[[], str]) -> None:
        self._stack.append((label, undo_fn))
        if len(self._stack) > self._max:
            self._stack.pop(0)

    def undo_last(self) -> tuple[bool, str]:
        if not self._stack:
            return False, ""
        label, fn = self._stack.pop()
        try:
            msg = fn()
            return True, msg or f"Undid: {label}"
        except Exception as exc:
            return False, f"Undo failed for {label}: {exc}"


# ---------------- #24 Custom Voice Aliases & Shortcuts ----------------

DEFAULT_ALIASES: dict[str, list[str]] = {
    "study mode": ["brightness down", "volume 25%"],
    "focus mode": ["minimize all", "mute"],
    "work setup": ["open microsoft edge", "open notepad"],
}


class AliasStore:
    def __init__(self, path: Path = ALIASES_FILE) -> None:
        self.path = path
        self.aliases: dict[str, list[str]] = self._load()

    def _load(self) -> dict[str, list[str]]:
        if not self.path.exists():
            return dict(DEFAULT_ALIASES)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else dict(DEFAULT_ALIASES)
        except Exception:
            return dict(DEFAULT_ALIASES)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self.aliases, indent=2, ensure_ascii=False), encoding="utf-8")

    def set_alias(self, phrase: str, commands: list[str]) -> str:
        key = " ".join(phrase.strip().lower().split())
        self.aliases[key] = [c.strip() for c in commands if c.strip()]
        self.save()
        return key

    def match(self, text: str) -> Optional[list[str]]:
        key = " ".join((text or "").strip().lower().rstrip("?.!").split())
        return self.aliases.get(key)
