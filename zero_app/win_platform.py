"""DPI-aware Win32 helpers: window enumeration, Private mode rects, password manager blackout,
SendInput (Drive mode), PostMessage (Background mode), Esc×2 kill switch & takeover hooks,
global hotkeys, and startup shortcut helper."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import re
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

# Make process Per-Monitor DPI v2 aware immediately on import
if sys.platform == "win32":
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass

user32 = ctypes.windll.user32 if sys.platform == "win32" else None
kernel32 = ctypes.windll.kernel32 if sys.platform == "win32" else None
dwmapi = ctypes.windll.dwmapi if sys.platform == "win32" else None

# Password manager process names to black out in screenshots for safety
PASSWORD_MANAGER_EXES = frozenset({
    "1password.exe",
    "bitwarden.exe",
    "keepassxc.exe",
    "keepass.exe",
    "dashlane.exe",
    "lastpass.exe",
    "protonpass.exe",
    "proton pass.exe",
    "credentialuibroker.exe",
    "enpass.exe",
    "roboform.exe",
})

# Virtual-key map for Zero command grammar
VK_MAP: dict[str, int] = {
    "return": 0x0D, "enter": 0x0D,
    "tab": 0x09,
    "space": 0x20,
    "escape": 0x1B, "esc": 0x1B,
    "backspace": 0x08, "delete": 0x2E, "del": 0x2E, "forwarddelete": 0x2E,
    "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pgup": 0x21, "pagedown": 0x22, "pgdn": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "insert": 0x2D, "capslock": 0x14,
    "shift": 0x10, "leftshift": 0xA0, "rightshift": 0xA1,
    "ctrl": 0x11, "control": 0x11, "leftctrl": 0xA2, "rightctrl": 0xA3,
    "alt": 0x12, "option": 0x12, "leftalt": 0xA4, "rightalt": 0xA5,
    "win": 0x5B, "super": 0x5B, "cmd": 0x5B, "command": 0x5B, "meta": 0x5B,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "-": 0xBD, "=": 0xBB, "[": 0xDB, "]": 0xDD, "\\": 0xDC,
    ";": 0xBA, "'": 0xDE, ",": 0xBC, ".": 0xBE, "/": 0xBF, "`": 0xC0,
}

# Constants
EVENT_TAG = 0x46524545  # "FREE" marker in dwExtraInfo so our own hooks ignore synthetic input
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000

WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MOUSEWHEEL = 0x020A
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
HC_ACTION = 0
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
GWL_EXSTYLE = -20
SW_RESTORE = 9

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wt.DWORD), ("u", _INPUT_UNION)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT),
        ("mouseData", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


@dataclass
class WindowInfo:
    hwnd: int
    pid: int
    exe: str
    title: str
    rect: tuple[int, int, int, int]  # left, top, right, bottom (physical px)


def primary_screen_rect() -> tuple[int, int, int, int]:
    return 0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
    ]


def _monitor_info_rect(hmon, work_area: bool = False) -> tuple[int, int, int, int]:
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
        rc = mi.rcWork if work_area else mi.rcMonitor
        w = max(1, int(rc.right - rc.left))
        h = max(1, int(rc.bottom - rc.top))
        return int(rc.left), int(rc.top), w, h
    return primary_screen_rect()


def monitor_rect_for_window(hwnd: int, work_area: bool = False) -> tuple[int, int, int, int]:
    """Return (left, top, width, height) of the monitor hosting hwnd (or primary if unavailable)."""
    if sys.platform != "win32" or user32 is None or not hwnd:
        return primary_screen_rect()
    try:
        hmon = user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        return _monitor_info_rect(hmon, work_area=work_area)
    except Exception:
        return primary_screen_rect()


def monitor_rect_for_point(x: int, y: int, work_area: bool = False) -> tuple[int, int, int, int]:
    """Return (left, top, width, height) of the monitor nearest physical point (x, y)."""
    if sys.platform != "win32" or user32 is None:
        return primary_screen_rect()
    try:
        pt = wt.POINT(int(x), int(y))
        hmon = user32.MonitorFromPoint(pt, 2)  # MONITOR_DEFAULTTONEAREST
        return _monitor_info_rect(hmon, work_area=work_area)
    except Exception:
        return primary_screen_rect()


def virtual_screen_rect() -> tuple[int, int, int, int]:
    """Return full multi-monitor virtual desktop (left, top, width, height) including negative offsets."""
    if sys.platform != "win32":
        return primary_screen_rect()
    left = int(user32.GetSystemMetrics(76))
    top = int(user32.GetSystemMetrics(77))
    width = int(user32.GetSystemMetrics(78))
    height = int(user32.GetSystemMetrics(79))
    if width <= 0 or height <= 0:
        return primary_screen_rect()
    return (left, top, width, height)


def find_active_popup_hwnd() -> int:
    """Return HWND of an open Win32 context menu (#32768) or active popup dialog owned by another app."""
    if sys.platform != "win32" or user32 is None:
        return 0
    my_pid = os.getpid()
    # 1. Classic Win32 context menu (#32768)
    menu_hwnd = int(user32.FindWindowW("#32768", None) or 0)
    if menu_hwnd and user32.IsWindowVisible(menu_hwnd):
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(menu_hwnd, ctypes.byref(pid))
        if pid.value != my_pid:
            return menu_hwnd
    # 2. Owned popup window (Save As / Confirm / Flyout dialogs)
    fg = user32.GetForegroundWindow()
    if fg:
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))
        if pid.value != my_pid:
            owner = int(user32.GetWindow(fg, 4) or 0)  # GW_OWNER = 4
            if owner and user32.IsWindowVisible(fg):
                return int(fg)
    return 0


def cursor_pos() -> tuple[int, int]:
    pt = wt.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def _exe_for_pid(pid: int) -> str:
    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return os.path.basename(buf.value)
        return ""
    finally:
        kernel32.CloseHandle(h)


def _window_rect(hwnd: int) -> tuple[int, int, int, int]:
    rect = wt.RECT()
    if dwmapi is not None:
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)
        )
        if hr == 0:
            return rect.left, rect.top, rect.right, rect.bottom
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return rect.left, rect.top, rect.right, rect.bottom


def _is_cloaked(hwnd: int) -> bool:
    if dwmapi is None:
        return False
    cloaked = wt.DWORD(0)
    hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return hr == 0 and cloaked.value != 0


def list_visible_windows(
    exclude_pid: int | None = None,
    include_minimized: bool = False,
) -> list[WindowInfo]:
    """Enumerate visible top-level windows in Z-order (topmost first).

    Pass include_minimized=True when searching for already-running apps to restore
    instead of spawning duplicate minimized windows.
    """
    if user32 is None:
        return []
    result: list[WindowInfo] = []
    my_pid = os.getpid() if exclude_pid is None else exclude_pid
    WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _lp):
        if not user32.IsWindowVisible(hwnd):
            return True
        is_min = bool(user32.IsIconic(hwnd))
        if is_min and not include_minimized:
            return True
        if _is_cloaked(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        rect = _window_rect(hwnd)
        if not is_min and (rect[2] - rect[0] < 40 or rect[3] - rect[1] < 40):
            return True
        pid = wt.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == my_pid:
            return True
        exe = _exe_for_pid(pid.value)
        if exe.lower() in ("textinputhost.exe", "shellexperiencehost.exe", "applicationframehost.exe"):
            # Skip shell hosts unless needed; Store app children are found separately if visible
            if exe.lower() != "applicationframehost.exe":
                return True
        result.append(WindowInfo(hwnd=int(hwnd), pid=int(pid.value), exe=exe, title=title, rect=rect))
        return True

    user32.EnumWindows(WNDENUMPROC(_cb), 0)
    return result


def frontmost_window() -> Optional[WindowInfo]:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    length = user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(max(1, length + 1))
    user32.GetWindowTextW(hwnd, buf, max(1, length + 1))
    return WindowInfo(
        hwnd=int(hwnd),
        pid=int(pid.value),
        exe=_exe_for_pid(pid.value),
        title=buf.value.strip(),
        rect=_window_rect(hwnd),
    )


_WIN_ALIASES: dict[str, str] = {
    "vscode": "code",
    "visualstudiocode": "code",
    "chrome": "chrome",
    "googlechrome": "chrome",
    "edge": "msedge",
    "microsoftedge": "msedge",
    "fileexplorer": "explorer",
    "files": "explorer",
    "taskmanager": "taskmgr",
}


def find_target_windows(target_app: str, include_minimized: bool = True) -> list[WindowInfo]:
    raw = (target_app or "").strip().lower().removesuffix(".exe")
    if not raw:
        return []
    compact = re.sub(r"[\s\-_]+", "", raw)
    alias = _WIN_ALIASES.get(compact, compact)
    wins = list_visible_windows(include_minimized=include_minimized)
    matched = [
        w for w in wins
        if (exe_c := re.sub(r"[\s\-_]+", "", w.exe.lower().removesuffix(".exe"))) in (compact, alias)
        or raw in w.title.lower()
        or (len(compact) >= 4 and compact in re.sub(r"[\s\-_]+", "", w.title.lower()))
    ]
    return matched


def set_window_state(hwnd: int, state: str) -> bool:
    """Minimize (SW_MINIMIZE=6), maximize (SW_MAXIMIZE=3), or restore (SW_RESTORE=9) a window instantly."""
    if sys.platform != "win32" or user32 is None or not hwnd:
        return False
    cmd_map = {"minimize": 6, "maximize": 3, "restore": 9}
    sw = cmd_map.get((state or "").lower())
    if sw is None:
        return False
    try:
        user32.ShowWindow(int(hwnd), sw)
        if sw in (3, 9):
            user32.SetForegroundWindow(int(hwnd))
        return True
    except Exception:
        return False


def password_manager_rects(windows: list[WindowInfo] | None = None) -> list[tuple[int, int, int, int]]:
    """Return physical-pixel rectangles of visible password manager windows to black out."""
    wins = windows if windows is not None else list_visible_windows()
    rects: list[tuple[int, int, int, int]] = []
    for w in wins:
        exe_l = w.exe.lower()
        if exe_l in PASSWORD_MANAGER_EXES:
            rects.append(w.rect)
        elif exe_l == "explorer.exe" and w.title == "Credential Manager":
            rects.append(w.rect)
    return rects


def blackout_rects(img, rects: list[tuple[int, int, int, int]], origin_x: int = 0, origin_y: int = 0):
    """Draw opaque black boxes over sensitive rectangles on a PIL Image."""
    if not rects:
        return img
    from PIL import ImageDraw

    draw = ImageDraw.Draw(img)
    w, h = img.size
    for l, t, r, b in rects:
        x1 = max(0, min(w, l - origin_x))
        y1 = max(0, min(h, t - origin_y))
        x2 = max(0, min(w, r - origin_x))
        y2 = max(0, min(h, b - origin_y))
        if x2 > x1 and y2 > y1:
            draw.rectangle((x1, y1, x2, y2), fill=(0, 0, 0))
    return img


def focus_window(hwnd: int) -> bool:
    """Focus hwnd with zero extra delay on normal calls; lazy VK_MENU unlock only if blocked by Windows."""
    if sys.platform != "win32" or user32 is None or not hwnd:
        return False
    try:
        h = int(hwnd)
        if user32.IsIconic(h):
            user32.ShowWindow(h, SW_RESTORE)
        if user32.SetForegroundWindow(h) and int(user32.GetForegroundWindow() or 0) == h:
            return True
        # Lazy Alt-key foreground lock bypass (UpDive pattern — never runs when SetForegroundWindow succeeds!)
        user32.keybd_event(0x12, 0, 0, 0)  # VK_MENU down
        user32.keybd_event(0x12, 0, KEYEVENTF_KEYUP, 0)  # VK_MENU up
        user32.BringWindowToTop(h)
        user32.SetForegroundWindow(h)
        return int(user32.GetForegroundWindow() or 0) == h
    except Exception:
        return False



def is_window_maximized(hwnd: int) -> bool:
    """True when hwnd is maximized (IsZoomed). False off-Windows."""
    if sys.platform != "win32" or user32 is None or not hwnd:
        return False
    try:
        return bool(user32.IsZoomed(int(hwnd)))
    except Exception:
        return False


def dpi_scale_for_window(hwnd: int) -> float:
    """Window DPI scale (1.0 = 96 DPI). 1.0 off-Windows/on failure."""
    if sys.platform != "win32" or user32 is None or not hwnd:
        return 1.0
    try:
        dpi = int(user32.GetDpiForWindow(int(hwnd)) or 96)
        return dpi / 96.0 if dpi > 0 else 1.0
    except Exception:
        return 1.0


def window_at_point(x: int, y: int) -> Optional[WindowInfo]:
    """Topmost visible non-Zero window containing physical point (x, y)."""
    for w in list_visible_windows():
        l, t, r, b = w.rect
        if l <= int(x) < r and t <= int(y) < b:
            return w
    return None


def mapped_window_context(x: int, y: int) -> dict:
    """Context dict for recording a mapped tap at (x, y).

    Keys: rect, title, app (exe), maximized, screen_size, dpi_scale, hwnd.
    Falls back to primary-screen rect off-Windows so UI/tests still work.
    """
    w = window_at_point(x, y) if sys.platform == "win32" else None
    if w is not None:
        mon = monitor_rect_for_window(w.hwnd)
        return {"hwnd": w.hwnd, "rect": w.rect, "title": w.title,
                "app": w.exe, "maximized": is_window_maximized(w.hwnd),
                "screen_size": (mon[2], mon[3]),
                "dpi_scale": dpi_scale_for_window(w.hwnd)}
    if sys.platform == "win32" and user32 is not None:
        mon = monitor_rect_for_point(x, y)
        rect = (mon[0], mon[1], mon[0] + mon[2], mon[1] + mon[3])
        return {"hwnd": 0, "rect": rect, "title": "", "app": "",
                "maximized": False, "screen_size": (mon[2], mon[3]),
                "dpi_scale": 1.0}
    return {"hwnd": 0, "rect": (0, 0, 1920, 1080), "title": "", "app": "",
            "maximized": False, "screen_size": (1920, 1080),
            "dpi_scale": 1.0}


def is_desktop_foreground() -> bool:
    """Return True when Windows desktop shell (Progman/WorkerW) is the foreground window."""
    if sys.platform != "win32" or user32 is None:
        return False
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return True
    cls_buf = ctypes.create_unicode_buffer(64)
    user32.GetClassNameW(hwnd, cls_buf, 64)
    return cls_buf.value in ("Progman", "WorkerW", "SysListView32")


def minimize_all_windows(exclude_pid: int | None = None, wait_s: float = 0.45) -> bool:
    """Minimize all visible windows cleanly (never toggles back open like Win+D)."""
    if sys.platform != "win32" or user32 is None:
        return False
    # Fast path: desktop already visible -> skip COM MinimizeAll + DWM sleep!
    if is_desktop_foreground():
        return True
    minimized_any = False
    try:
        import pythoncom  # type: ignore
        import win32com.client  # type: ignore

        pythoncom.CoInitialize()
        try:
            shell = win32com.client.Dispatch("Shell.Application")
            shell.MinimizeAll()
            minimized_any = True
        finally:
            pythoncom.CoUninitialize()
    except Exception:
        minimized_any = False

    if not minimized_any:
        my_pid = os.getpid() if exclude_pid is None else exclude_pid
        shell_classes = {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "DV2ControlHost"}
        WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

        def _cb(hwnd, _lp):
            nonlocal minimized_any
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd) or _is_cloaked(hwnd):
                return True
            pid = wt.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value == my_pid:
                return True
            cls_buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls_buf, 64)
            if cls_buf.value in shell_classes:
                return True
            if user32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            user32.ShowWindow(hwnd, 6)  # SW_MINIMIZE
            minimized_any = True
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)

    # Give DWM minimize animation time to reveal desktop icons cleanly
    if wait_s > 0:
        deadline = time.monotonic() + wait_s
        time.sleep(min(0.16, wait_s))
        while time.monotonic() < deadline:
            if is_desktop_foreground():
                break
            time.sleep(0.04)
    return minimized_any


def _send_input(item: INPUT) -> bool:
    sent = user32.SendInput(1, ctypes.byref(item), ctypes.sizeof(INPUT))
    return sent == 1


def _vk_from_name(key: str) -> Optional[int]:
    k = key.strip().lower()
    if k in VK_MAP:
        return VK_MAP[k]
    if len(k) == 1:
        vk = user32.VkKeyScanW(ord(k))
        if vk != -1:
            return vk & 0xFF
    return None


# ---------------- Drive Mode (SendInput) ----------------

class DriveInput:
    """Real mouse and keyboard injection tagged with EVENT_TAG."""

    def __init__(self) -> None:
        self.held_vks: set[int] = set()
        self.held_buttons: set[str] = set()

    def move(self, x: int, y: int) -> None:
        vl, vt_y, vw, vh = virtual_screen_rect()
        nx = max(0, min(65535, int(round((x - vl) * 65535 / max(1, vw - 1)))))
        ny = max(0, min(65535, int(round((y - vt_y) * 65535 / max(1, vh - 1)))))
        inp = INPUT(type=INPUT_MOUSE)
        inp.u.mi = MOUSEINPUT(
            dx=nx, dy=ny, mouseData=0,
            dwFlags=MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
            time=0, dwExtraInfo=EVENT_TAG,
        )
        _send_input(inp)

    def _mouse_flag(self, flag: int, data: int = 0) -> None:
        inp = INPUT(type=INPUT_MOUSE)
        inp.u.mi = MOUSEINPUT(dx=0, dy=0, mouseData=data, dwFlags=flag, time=0, dwExtraInfo=EVENT_TAG)
        _send_input(inp)

    def click(self, x: int, y: int, button: str = "left", count: int = 1) -> None:
        self.move(x, y)
        time.sleep(0.015)
        down, up = {
            "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
            "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
            "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
        }.get(button, (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP))
        for i in range(max(1, count)):
            self._mouse_flag(down)
            time.sleep(0.015)
            self._mouse_flag(up)
            if i + 1 < count:
                time.sleep(0.05)

    def drag(self, x1: int, y1: int, x2: int, y2: int, steps: int = 12) -> None:
        self.move(x1, y1)
        time.sleep(0.02)
        self._mouse_flag(MOUSEEVENTF_LEFTDOWN)
        self.held_buttons.add("left")
        try:
            for i in range(1, steps + 1):
                px = int(x1 + (x2 - x1) * i / steps)
                py = int(y1 + (y2 - y1) * i / steps)
                self.move(px, py)
                time.sleep(0.012)
        finally:
            self._mouse_flag(MOUSEEVENTF_LEFTUP)
            self.held_buttons.discard("left")

    def scroll(self, x: int, y: int, dx: int, dy: int) -> None:
        self.move(x, y)
        time.sleep(0.01)
        if dy:
            self._mouse_flag(MOUSEEVENTF_WHEEL, int(dy * 120) & 0xFFFFFFFF)
        if dx:
            self._mouse_flag(MOUSEEVENTF_HWHEEL, int(dx * 120) & 0xFFFFFFFF)

    def key_down(self, key: str) -> None:
        vk = _vk_from_name(key)
        if vk is None:
            return
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=0, time=0, dwExtraInfo=EVENT_TAG)
        if _send_input(inp):
            self.held_vks.add(vk)

    def key_up(self, key: str) -> None:
        vk = _vk_from_name(key)
        if vk is None:
            return
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=EVENT_TAG)
        _send_input(inp)
        self.held_vks.discard(vk)

    def press(self, combo: str) -> None:
        parts = [p.strip() for p in combo.split("+") if p.strip()]
        if not parts:
            return
        for p in parts:
            self.key_down(p)
            time.sleep(0.01)
        for p in reversed(parts):
            self.key_up(p)
            time.sleep(0.01)

    def hold_mouse(self, button: str = "left") -> None:
        down = {"left": MOUSEEVENTF_LEFTDOWN, "right": MOUSEEVENTF_RIGHTDOWN, "middle": MOUSEEVENTF_MIDDLEDOWN}.get(
            button, MOUSEEVENTF_LEFTDOWN
        )
        self._mouse_flag(down)
        self.held_buttons.add(button)

    def release_mouse(self, button: str = "left") -> None:
        up = {"left": MOUSEEVENTF_LEFTUP, "right": MOUSEEVENTF_RIGHTUP, "middle": MOUSEEVENTF_MIDDLEUP}.get(
            button, MOUSEEVENTF_LEFTUP
        )
        self._mouse_flag(up)
        self.held_buttons.discard(button)

    def _fast_clipboard_paste(self, text: str, check_hwnd: int = 0) -> bool:
        """Paste text via Ctrl+V (~35 ms vs ~1,200 ms char-by-char!), restoring previous plain clipboard."""
        if sys.platform != "win32":
            return False
        try:
            import win32clipboard  # type: ignore
            import win32con  # type: ignore
        except Exception:
            return False
        saved_text: Optional[str] = None
        opened = False
        for _attempt in range(2):
            try:
                win32clipboard.OpenClipboard()
                opened = True
                break
            except Exception:
                time.sleep(0.015)
        if not opened:
            return False
        try:
            if win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT):
                saved_text = str(win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT))
            win32clipboard.EmptyClipboard()
            win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
        except Exception:
            return False
        finally:
            try:
                win32clipboard.CloseClipboard()
            except Exception:
                pass

        if check_hwnd and user32 is not None and int(user32.GetForegroundWindow() or 0) != int(check_hwnd):
            return False
        self.press("ctrl+v")
        if saved_text is not None:
            def _restore():
                time.sleep(0.12)
                try:
                    win32clipboard.OpenClipboard()
                    try:
                        win32clipboard.EmptyClipboard()
                        win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, saved_text)
                    finally:
                        win32clipboard.CloseClipboard()
                except Exception:
                    pass
            threading.Thread(target=_restore, daemon=True).start()
        return True

    def type_text(
        self,
        text: str,
        abort_fn: Optional[Callable[[], bool]] = None,
        check_hwnd: int = 0,
        fast_paste: bool = True,
    ) -> tuple[bool, str]:
        """Type Unicode text rapidly (clipboard paste for >6 chars with restore, safe char fallback)."""
        if abort_fn and abort_fn():
            return False, "stopped"
        if check_hwnd and sys.platform == "win32" and user32 is not None:
            if int(user32.GetForegroundWindow() or 0) != int(check_hwnd):
                return False, "target_window_changed"
        if fast_paste and len(text) > 6 and "\n" not in text and "\t" not in text:
            if self._fast_clipboard_paste(text, check_hwnd=check_hwnd):
                return True, ""
        for ch in text:
            if abort_fn and abort_fn():
                self.release_all()
                return False, "stopped"
            if check_hwnd and sys.platform == "win32" and user32 is not None:
                if int(user32.GetForegroundWindow() or 0) != int(check_hwnd):
                    self.release_all()
                    return False, "target_window_changed"
            if ch == "\n":
                self.press("return")
            elif ch == "\t":
                self.press("tab")
            else:
                code = ord(ch)
                down = INPUT(type=INPUT_KEYBOARD)
                down.u.ki = KEYBDINPUT(wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE, time=0, dwExtraInfo=EVENT_TAG)
                up = INPUT(type=INPUT_KEYBOARD)
                up.u.ki = KEYBDINPUT(
                    wVk=0, wScan=code, dwFlags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, time=0, dwExtraInfo=EVENT_TAG
                )
                _send_input(down)
                _send_input(up)
            time.sleep(0.008)
        return True, ""

    def release_all(self) -> list[str]:
        released: list[str] = []
        for vk in list(self.held_vks):
            inp = INPUT(type=INPUT_KEYBOARD)
            inp.u.ki = KEYBDINPUT(wVk=vk, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=EVENT_TAG)
            _send_input(inp)
            released.append(f"vk_{vk}")
        self.held_vks.clear()
        for btn in list(self.held_buttons):
            self.release_mouse(btn)
            released.append(f"mouse_{btn}")
        return released


# ---------------- Background Mode (PostMessage) ----------------

def _make_lparam(x: int, y: int) -> int:
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def _child_at_point(screen_x: int, screen_y: int, target_pids: set[int]) -> Optional[tuple[int, int, int]]:
    pt = wt.POINT(screen_x, screen_y)
    hwnd = user32.WindowFromPoint(pt)
    if not hwnd:
        return None
    pid = wt.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if target_pids and pid.value not in target_pids:
        return None
    c_pt = wt.POINT(screen_x, screen_y)
    user32.ScreenToClient(hwnd, ctypes.byref(c_pt))
    return int(hwnd), int(c_pt.x), int(c_pt.y)


def background_click(x: int, y: int, target_pids: set[int], button: str = "left", count: int = 1) -> tuple[bool, str]:
    hit = _child_at_point(x, y, target_pids)
    if not hit:
        return False, "off_target_window"
    hwnd, cx, cy = hit
    lp = _make_lparam(cx, cy)
    for i in range(max(1, count)):
        if button == "right":
            user32.PostMessageW(hwnd, WM_RBUTTONDOWN, 2, lp)
            user32.PostMessageW(hwnd, WM_RBUTTONUP, 0, lp)
        elif button == "middle":
            user32.PostMessageW(hwnd, WM_MBUTTONDOWN, 16, lp)
            user32.PostMessageW(hwnd, WM_MBUTTONUP, 0, lp)
        else:
            msg = WM_LBUTTONDBLCLK if i > 0 and count >= 2 else WM_LBUTTONDOWN
            user32.PostMessageW(hwnd, msg, 1, lp)
            user32.PostMessageW(hwnd, WM_LBUTTONUP, 0, lp)
        time.sleep(0.02)
    return True, ""


def background_type(hwnd: int, text: str) -> tuple[bool, str]:
    if not hwnd:
        return False, "no_target_app"
    for ch in text:
        if ch == "\n":
            user32.PostMessageW(hwnd, WM_KEYDOWN, 0x0D, 0)
            user32.PostMessageW(hwnd, WM_KEYUP, 0x0D, 0)
        else:
            user32.PostMessageW(hwnd, WM_CHAR, ord(ch), 0)
        time.sleep(0.008)
    return True, ""


def background_press(hwnd: int, key: str) -> tuple[bool, str]:
    if "+" in key:
        return False, "background_focus: modifier shortcuts need Drive mode"
    vk = _vk_from_name(key)
    if vk is None:
        return False, f"unknown_key: {key}"
    user32.PostMessageW(hwnd, WM_KEYDOWN, vk, 0)
    time.sleep(0.015)
    user32.PostMessageW(hwnd, WM_KEYUP, vk, 0)
    return True, ""


def background_scroll(x: int, y: int, target_pids: set[int], dy: int) -> tuple[bool, str]:
    hit = _child_at_point(x, y, target_pids)
    if not hit:
        return False, "off_target_window"
    hwnd, _, _ = hit
    wp = ((int(dy * 120) & 0xFFFF) << 16)
    lp = _make_lparam(x, y)
    user32.PostMessageW(hwnd, WM_MOUSEWHEEL, wp, lp)
    return True, ""


# ---------------- Global Input Hooks (Esc×2 + Takeover + Push-to-Talk) ----------------

def parse_hotkey(spec: str) -> tuple[int, int]:
    """Parse 'Ctrl+Space' or 'Ctrl+Shift+Space' into (modifiers, vk)."""
    mods = MOD_NOREPEAT
    vk = 0
    for token in (spec or "").replace(" ", "").split("+"):
        t = token.lower()
        if t in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif t == "shift":
            mods |= MOD_SHIFT
        elif t in ("alt", "option"):
            mods |= MOD_ALT
        elif t in ("win", "cmd", "super", "meta"):
            mods |= MOD_WIN
        else:
            v = _vk_from_name(t)
            if v:
                vk = v
    return mods, vk


# Virtual keys polled for touch-to-pause: mouse buttons + common typing keys.
# Esc (0x1B) and the talk hotkey are handled separately and excluded by caller.
TOUCH_PAUSE_VKS: tuple[int, ...] = (
    0x01, 0x02, 0x04,  # left / right / middle mouse buttons
    0x08, 0x09, 0x0D, 0x20,  # backspace, tab, enter, space
    *range(0x30, 0x3A),  # 0-9
    *range(0x41, 0x5B),  # A-Z
    0x25, 0x26, 0x27, 0x28,  # arrows
    0x2E,  # delete
)


def touch_pause_trigger(
    prev_down: set[int],
    cur_down: set[int],
    *,
    mouse_moved_px: int = 0,
    threshold_px: int = 22,
    ignore_vks: frozenset[int] | set[int] = frozenset(),
) -> bool:
    """Pure touch-to-pause decision: fresh user key/click press or mouse grab.

    Only *new* presses count (a key held since before the task started does
    not pause it), and synthetic-input windows are handled by the caller via
    ``notify_synthetic_input`` so Zero's own clicks/typing never self-pause.
    """
    if mouse_moved_px > threshold_px:
        return True
    fresh = (cur_down - prev_down) - set(ignore_vks)
    return bool(fresh)


class SafetyHookThread:
    """100% NON-BLOCKING global hotkey & safety monitor (zero WH_MOUSE_LL / WH_KEYBOARD_LL hooks!).

    Uses ONLY:
      - Win32 RegisterHotKey (kernel-handled, zero input blocking) for popover toggle & push-to-talk
      - Lightweight GetAsyncKeyState / GetCursorPos polling for Esc×2 kill switch and Drive takeover

    This can NEVER freeze or block Windows mouse/keyboard input, even under heavy CPU load.
    """

    def __init__(
        self,
        on_escape_twice: Callable[[], None],
        on_takeover: Callable[[], None],
        on_toggle_popover: Optional[Callable[[], None]] = None,
        on_talk_down: Optional[Callable[[], None]] = None,
        on_talk_up: Optional[Callable[[], None]] = None,
        on_toggle_map: Optional[Callable[[], None]] = None,
        talk_hotkey: str = "Ctrl+Space",
        toggle_hotkey: str = "Ctrl+Shift+Space",
        map_hotkey: str = "Ctrl+Shift+M",
    ) -> None:
        self.on_escape_twice = on_escape_twice
        self.on_takeover = on_takeover
        self.on_toggle_popover = on_toggle_popover
        self.on_talk_down = on_talk_down
        self.on_talk_up = on_talk_up
        self.on_toggle_map = on_toggle_map
        self.talk_hotkey = talk_hotkey
        self.toggle_hotkey = toggle_hotkey
        self.map_hotkey = map_hotkey

        self.detect_takeover = False
        self.assistive_pointer = False
        self._last_esc = 0.0
        self._esc_was_down = False
        self._last_mouse_pt: Optional[tuple[int, int]] = None
        self._talk_active = False
        self._tid = 0
        self._thread: Optional[threading.Thread] = None
        self._poll_thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._ignore_until = 0.0
        self._prev_touch_down: set[int] = set()

    def notify_synthetic_input(self, duration_s: float = 0.12) -> None:
        """Ignore cursor/key polling briefly right after Zero injects input."""
        self._ignore_until = max(self._ignore_until, time.monotonic() + duration_s)

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._hotkey_loop, name="ZeroHotkeys", daemon=True)
        self._thread.start()
        self._poll_thread = threading.Thread(target=self._poll_loop, name="ZeroSafetyPoll", daemon=True)
        self._poll_thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._tid and user32 is not None:
            user32.PostThreadMessageW(self._tid, WM_QUIT, 0, 0)
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=1.5)
            self._poll_thread = None

    def _hotkey_loop(self) -> None:
        if user32 is None:
            return
        self._tid = kernel32.GetCurrentThreadId()
        talk_mods, talk_vk = parse_hotkey(self.talk_hotkey)
        tog_mods, tog_vk = parse_hotkey(self.toggle_hotkey)
        map_mods, map_vk = parse_hotkey(self.map_hotkey)

        HK_TOGGLE = 1
        HK_TALK = 2
        HK_MAP = 3
        # Set proper 64-bit ctypes signatures
        user32.RegisterHotKey.argtypes = [wt.HWND, ctypes.c_int, wt.UINT, wt.UINT]
        user32.RegisterHotKey.restype = wt.BOOL
        user32.UnregisterHotKey.argtypes = [wt.HWND, wt.UINT]
        user32.UnregisterHotKey.restype = wt.BOOL
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
        user32.PeekMessageW.restype = wt.BOOL

        if tog_vk:
            user32.RegisterHotKey(None, HK_TOGGLE, tog_mods, tog_vk)
        if talk_vk and (talk_mods, talk_vk) != (tog_mods, tog_vk):
            user32.RegisterHotKey(None, HK_TALK, talk_mods, talk_vk)
        if map_vk and (map_mods, map_vk) not in ((tog_mods, tog_vk), (talk_mods, talk_vk)):
            user32.RegisterHotKey(None, HK_MAP, map_mods, map_vk)

        msg = wt.MSG()
        try:
            while not self._stop.is_set():
                # Non-blocking message pump so stop() always exits immediately
                while user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    if msg.message == WM_QUIT:
                        return
                    if msg.message == WM_HOTKEY:
                        if msg.wParam == HK_TOGGLE and self.on_toggle_popover:
                            threading.Thread(target=self.on_toggle_popover, daemon=True).start()
                        elif msg.wParam == HK_MAP and self.on_toggle_map:
                            threading.Thread(target=self.on_toggle_map, daemon=True).start()
                        elif msg.wParam == HK_TALK and not self._talk_active and self.on_talk_down:
                            self._talk_active = True
                            threading.Thread(target=self.on_talk_down, daemon=True).start()
                time.sleep(0.03)
        finally:
            user32.UnregisterHotKey(None, HK_TOGGLE)
            user32.UnregisterHotKey(None, HK_TALK)
            user32.UnregisterHotKey(None, HK_MAP)

    def _poll_loop(self) -> None:
        if user32 is None:
            return
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = wt.SHORT

        _, talk_vk = parse_hotkey(self.talk_hotkey)

        while not self._stop.is_set():
            now = time.monotonic()

            # 1) Single Esc while acting (instant stop), Esc×2 within 1.0s when idle (never blocks keyboard!)
            esc_down = bool(user32.GetAsyncKeyState(0x1B) & 0x8000)
            if esc_down and not self._esc_was_down:
                if self.detect_takeover or (now - self._last_esc <= 1.0):
                    self._last_esc = 0.0
                    threading.Thread(target=self.on_escape_twice, daemon=True).start()
                else:
                    self._last_esc = now
            self._esc_was_down = esc_down

            # 2) Detect release of hold-to-talk key
            if self._talk_active and talk_vk:
                if not (user32.GetAsyncKeyState(talk_vk) & 0x8000):
                    self._talk_active = False
                    if self.on_talk_up:
                        threading.Thread(target=self.on_talk_up, daemon=True).start()

            # 3) Touch-to-pause: user grabs mouse OR presses key/click while
            #    Zero is acting. Synthetic input windows (notify_synthetic_input,
            #    refreshed by every DriveInput call) are ignored so Zero never
            #    pauses itself; only fresh presses count.
            if self.detect_takeover and now > self._ignore_until:
                pt = cursor_pos()
                moved = 0
                if self._last_mouse_pt is not None:
                    moved = abs(pt[0] - self._last_mouse_pt[0]) + abs(pt[1] - self._last_mouse_pt[1])
                threshold = 50 if self.assistive_pointer else 22
                cur_down = {
                    vk for vk in TOUCH_PAUSE_VKS
                    if user32.GetAsyncKeyState(vk) & 0x8000
                }
                ignore = {0x1B}
                if talk_vk:
                    ignore.add(talk_vk)
                if touch_pause_trigger(
                    self._prev_touch_down, cur_down,
                    mouse_moved_px=moved, threshold_px=threshold,
                    ignore_vks=ignore,
                ):
                    self.detect_takeover = False
                    self._prev_touch_down = set()
                    threading.Thread(target=self.on_takeover, daemon=True).start()
                else:
                    self._prev_touch_down = cur_down
                self._last_mouse_pt = pt
            else:
                self._last_mouse_pt = cursor_pos() if self.detect_takeover else None
                if not self.detect_takeover:
                    self._prev_touch_down = set()

            time.sleep(0.035)


def make_window_click_through(hwnd: int) -> bool:
    """Force Win32 WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
    so clicks ALWAYS pass cleanly through the overlay to windows underneath."""
    if sys.platform != "win32" or not hwnd:
        return False
    GWL_EXSTYLE = -20
    WS_EX_LAYERED = 0x00080000
    WS_EX_TRANSPARENT = 0x00000020
    WS_EX_TOOLWINDOW = 0x00000080
    WS_EX_NOACTIVATE = 0x08000000

    # Use 64-bit SetWindowLongPtrW / GetWindowLongPtrW safely
    is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
    get_style = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
    set_style = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
    get_style.argtypes = [wt.HWND, ctypes.c_int]
    get_style.restype = ctypes.c_ssize_t
    set_style.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_ssize_t]
    set_style.restype = ctypes.c_ssize_t

    cur = get_style(hwnd, GWL_EXSTYLE)
    want = cur | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
    set_style(hwnd, GWL_EXSTYLE, want)
    after = get_style(hwnd, GWL_EXSTYLE)
    return bool((after & WS_EX_TRANSPARENT) and (after & WS_EX_LAYERED))


def is_window_click_through(hwnd: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
    get_style = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
    get_style.argtypes = [wt.HWND, ctypes.c_int]
    get_style.restype = ctypes.c_ssize_t
    cur = get_style(hwnd, -20)
    return bool((cur & 0x00000020) and (cur & 0x00080000))


def exclude_from_capture(hwnd: int) -> bool:
    """Exclude window from screenshots/screen capture (WDA_EXCLUDEFROMCAPTURE = 0x11)
    so Zero's Popover, Mini-Dock, Caption Bubble, and Guide Arrows are invisible to the AI."""
    if sys.platform != "win32" or not hwnd:
        return False
    WDA_EXCLUDEFROMCAPTURE = 0x00000011
    try:
        fn = user32.SetWindowDisplayAffinity
        fn.argtypes = [wt.HWND, wt.DWORD]
        fn.restype = wt.BOOL
        return bool(fn(hwnd, WDA_EXCLUDEFROMCAPTURE))
    except Exception:
        return False


def get_display_affinity(hwnd: int) -> int:
    if sys.platform != "win32" or not hwnd:
        return 0
    aff = wt.DWORD(0)
    try:
        fn = user32.GetWindowDisplayAffinity
        fn.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        fn.restype = wt.BOOL
        if fn(hwnd, ctypes.byref(aff)):
            return int(aff.value)
    except Exception:
        pass
    return 0


def set_windows_autostart(enabled: bool, target_cmd: str) -> bool:
    """Toggle HKCU Run registry key so Zero can launch cleanly at login."""
    if sys.platform != "win32":
        return False
    import winreg

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
    name = "ZeroDesktop"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as key:
            if enabled:
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, target_cmd)
            else:
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
        return True
    except Exception:
        return False


# ---------------- Smart Windows App Resolver ----------------

_APP_ALIASES: dict[str, str] = {
    "edge": "msedge",
    "microsoft edge": "msedge",
    "ms edge": "msedge",
    "msedge": "msedge",
    "chrome": "chrome",
    "google chrome": "chrome",
    "brave": "brave",
    "brave browser": "brave",
    "firefox": "firefox",
    "mozilla firefox": "firefox",
    "file explorer": "explorer",
    "explorer": "explorer",
    "files": "explorer",
    "calculator": "calc",
    "calc": "calc",
    "notepad": "notepad",
    "paint": "mspaint",
    "task manager": "taskmgr",
    "cmd": "cmd",
    "command prompt": "cmd",
    "terminal": "wt",
    "windows terminal": "wt",
    "powershell": "powershell",
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
    "control panel": "control",
    "snipping tool": "ms-screenclip:",
    "word": "winword",
    "microsoft word": "winword",
    "excel": "excel",
    "microsoft excel": "excel",
    "powerpoint": "powerpnt",
    "vs code": "code",
    "vscode": "code",
    "visual studio code": "code",
    "store": "ms-windows-store:",
    "microsoft store": "ms-windows-store:",
}

_START_MENU_CACHE: dict[str, str] = {}
_START_MENU_CACHE_TIME = 0.0


def _start_menu_shortcuts() -> dict[str, str]:
    global _START_MENU_CACHE, _START_MENU_CACHE_TIME
    import pathlib

    if _START_MENU_CACHE and (time.monotonic() - _START_MENU_CACHE_TIME) < 120.0:
        return _START_MENU_CACHE
    mapping: dict[str, str] = {}
    roots = [
        pathlib.Path(os.environ.get("ProgramData", r"C:\ProgramData")) / r"Microsoft\Windows\Start Menu\Programs",
        pathlib.Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
    ]
    for root in roots:
        if not root.exists():
            continue
        try:
            for lnk in root.rglob("*.lnk"):
                stem = lnk.stem.strip().lower()
                if stem and stem not in mapping:
                    mapping[stem] = str(lnk)
        except Exception:
            continue
    _START_MENU_CACHE = mapping
    _START_MENU_CACHE_TIME = time.monotonic()
    return mapping


def _app_paths_exe(exe_name: str) -> Optional[str]:
    if sys.platform != "win32":
        return None
    import winreg

    target = exe_name if exe_name.lower().endswith(".exe") else f"{exe_name}.exe"
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{target}") as k:
                val, _ = winreg.QueryValueEx(k, "")
                if val and os.path.exists(val):
                    return val
        except OSError:
            continue
    return None


_GENERIC_APP_TOKENS = {
    "disk", "local", "drive", "volume", "file", "files", "folder", "folders",
    "window", "app", "open", "launch", "start", "this", "that", "my", "the",
    "new", "pc", "computer", "item", "icon", "page", "tab", "button",
    "double", "click", "move", "show", "view", "system", "windows", "cleanup",
    "desktop", "from", "screen", "home", "back", "all", "here", "now", "please",
    "minimize", "minimise", "find", "locate", "check", "search", "current", "active",
    "browser", "shortcut", "task", "action", "option", "setting",
    "and", "com", "org", "net", "for", "with", "into", "onto", "then", "also",
    "some", "any", "one", "url", "site", "website", "link", "www", "http", "https",
}


def open_url_in_browser(url: str, browser: str = "", new_tab: bool = False) -> tuple[bool, str]:
    """Open URL in the explicitly requested browser (or Windows default browser)."""
    import shutil
    import subprocess
    import webbrowser

    target_url = (url or "").strip()
    if not target_url:
        return False, "empty_url"
    if not target_url.lower().startswith(("http://", "https://")):
        target_url = f"https://{target_url}"

    b_low = (browser or "").strip().lower()
    if b_low:
        alias = _APP_ALIASES.get(b_low, b_low)
        exe_path = _app_paths_exe(alias) or shutil.which(alias)
        if exe_path:
            try:
                args = [exe_path, target_url]
                si = subprocess.STARTUPINFO()
                si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                si.wShowWindow = 1  # SW_SHOWNORMAL
                subprocess.Popen(args, shell=False, startupinfo=si)
                return True, alias
            except Exception:
                pass
    webbrowser.open_new_tab(target_url)
    return True, "default"


def resolve_windows_app(query: str) -> Optional[str]:
    """Resolve a human app name, drive ('Local Disk D', 'D:'), or folder to a launchable target."""
    import shutil
    from .visual_grounding import parse_drive_or_path

    q = (query or "").strip().strip('"').strip("'").rstrip(".").lower()
    if not q:
        return None

    # Never pass URLs or multi-clause commands into Start Menu fuzzy matching!
    if re.search(r"https?://|\b[a-z0-9-]+\.(?:com|org|net|io|dev|ai|app|in|co|edu|gov|tv|me|gg)\b", q):
        return None
    if " and " in f" {q} " or "new tab" in q:
        return None

    # 0. Explicit drive letters / 'Local Disk D' / known user folders (prevents matching 'Disk Cleanup'!)
    drive_or_path = parse_drive_or_path(q)
    if drive_or_path:
        return drive_or_path

    # 1. Exact alias map (ms-settings:, msedge, chrome, ...)
    alias = _APP_ALIASES.get(q)
    if alias:
        if ":" in alias:
            return alias
        found_path = _app_paths_exe(alias) or shutil.which(alias)
        if found_path:
            return found_path

    # 2. Direct Start Menu .lnk exact or tight substring match
    shortcuts = _start_menu_shortcuts()
    if q in shortcuts:
        return shortcuts[q]
    for name, path in shortcuts.items():
        if q == name or (len(q) >= 4 and (q in name or name in q) and q not in _GENERIC_APP_TOKENS):
            # Guard against 'local disk d' matching 'disk cleanup' or 'zero from desktop' matching 'remote desktop connection'
            q_tokens = set(re.findall(r"[a-z0-9]+", q))
            n_tokens = set(re.findall(r"[a-z0-9]+", name))
            if q_tokens & {"desktop", "tab"} and q != name:
                continue
            if q_tokens & {"disk", "drive", "local", "volume"} and not (n_tokens & {"disk", "drive", "local"} and q_tokens <= n_tokens):
                continue
            return path

    # 3. Registry App Paths / PATH
    if alias:
        return alias
    app_path = _app_paths_exe(q) or shutil.which(q)
    if app_path:
        return app_path

    # 4. Distinctive WHOLE-WORD token match on Start Menu shortcuts (handles "microsft edge" typo -> matches "edge"!)
    #    Whole-word boundaries prevent "com" or "and" from matching "Node.js command prompt".
    tokens = [t for t in re.split(r"[\s\-_.]+", q) if len(t) >= 3 and t not in _GENERIC_APP_TOKENS]
    for tok in reversed(tokens):  # usually last word is distinctive: "edge", "chrome", "code"
        tok_re = re.compile(rf"\b{re.escape(tok)}\b")
        for name, path in shortcuts.items():
            if tok_re.search(name):
                return path
        if tok in _APP_ALIASES:
            a = _APP_ALIASES[tok]
            return _app_paths_exe(a) or shutil.which(a) or a

    return None


def prewarm_app_index() -> None:
    """Warm the Start Menu shortcut cache in the background (Vox-style <1 ms app launch)."""
    if sys.platform != "win32":
        return
    threading.Thread(target=_start_menu_shortcuts, name="ZeroAppIndexWarm", daemon=True).start()


def launch_windows_app(query: str) -> tuple[bool, str]:
    """Launch any installed Windows app, drive ('Local Disk D'), or folder visibly (SW_SHOWNORMAL)."""
    import subprocess

    target = resolve_windows_app(query)
    if not target:
        return False, "open_not_found"
    try:
        if target.startswith("shell:"):
            subprocess.Popen(["explorer.exe", target], shell=False)
            return True, "This PC"
        if sys.platform == "win32" and target.lower().endswith(".exe") and os.path.exists(target):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 1  # SW_SHOWNORMAL — never spawn minimized!
            subprocess.Popen([target], shell=False, startupinfo=si)
            return True, os.path.splitext(os.path.basename(target))[0]
        os.startfile(target)  # type: ignore[attr-defined]
        if re.match(r"^[A-Za-z]:\\?$", target):
            return True, f"Local Disk ({target[0].upper()}:)"
        label = os.path.splitext(os.path.basename(target))[0] if os.path.exists(target) else target
        return True, label
    except Exception:
        try:
            subprocess.Popen(["explorer.exe", target] if os.path.isdir(target) else [target], shell=False)
            return True, target
        except Exception:
            return False, "open_not_found"

