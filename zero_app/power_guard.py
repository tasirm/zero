"""Smart Battery & Idle Saver (#25): scales capture FPS down automatically when
battery is low or the user is idle — keeps laptop cool and responsive."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os

from .assistant_tools import battery_info


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]


def user_idle_seconds() -> float:
    if os.name != "nt":
        return 0.0
    lii = _LASTINPUTINFO()
    lii.cbSize = ctypes.sizeof(_LASTINPUTINFO)
    if ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
        tick = ctypes.windll.kernel32.GetTickCount()
        elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
        return elapsed_ms / 1000.0
    return 0.0


class PowerGuard:
    """Computes effective capture rate and low-power state."""

    def __init__(self, low_battery_pct: int = 22, idle_threshold_s: float = 120.0) -> None:
        self.low_battery_pct = low_battery_pct
        self.idle_threshold_s = idle_threshold_s

    def evaluate(self, base_fps: float) -> dict:
        bat = battery_info()
        idle_s = user_idle_seconds()
        low_bat = bat["has_battery"] and not bat["plugged_in"] and bat["percent"] <= self.low_battery_pct
        is_idle = idle_s >= self.idle_threshold_s
        if low_bat:
            return {"mode": "low_battery", "fps": min(base_fps, 0.5), "battery_pct": bat["percent"], "idle_s": idle_s}
        if is_idle:
            return {"mode": "idle_saver", "fps": min(base_fps, 0.5), "battery_pct": bat["percent"], "idle_s": idle_s}
        return {"mode": "normal", "fps": base_fps, "battery_pct": bat["percent"], "idle_s": idle_s}
