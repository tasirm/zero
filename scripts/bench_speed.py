r"""Real before/after speed benchmark: Python COM UIA vs Warm C# CacheRequest UIA + aim() click-snapping.

Run:  .\.venv\Scripts\python.exe scripts\bench_speed.py
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from zero_app.aim import aim_click, build_aim_controls
from zero_app.uia_backend import UIABackend
from zero_app.uia_fast import fast_uia_last_ms, scan_window_fast, shutdown_fast_uia
from zero_app.win_platform import list_visible_windows


def main() -> int:
    wins = list_visible_windows()
    if not wins:
        print("No visible windows found to benchmark.")
        return 0
    target = wins[0]
    print(f"Benchmark target: {target.exe} — {target.title[:50]} (hwnd={target.hwnd})")

    # 1. BEFORE: Python COM uiautomation scan
    py_uia = UIABackend()
    t0 = time.monotonic()
    py_res = py_uia.scan_window(target.hwnd, (0, 0), (1280, 720), (1366, 768), 1)
    py_ms = (time.monotonic() - t0) * 1000.0
    py_count = len(py_res.get("elements") or [])

    # 2. AFTER: Warm compiled C# UIAutomationClient (CacheRequest)
    cold = scan_window_fast(target.hwnd)
    cold_ms = fast_uia_last_ms()
    t1 = time.monotonic()
    warm = scan_window_fast(target.hwnd)
    warm_ms = (time.monotonic() - t1) * 1000.0
    warm_count = len(warm or [])

    # 3. Local aim() click-snapping speed (replaces 600-2000ms 2nd zoom-crop HTTP call!)
    ctrls = build_aim_controls(warm or [], 0, 0, 1366, 768)
    t2 = time.monotonic()
    for _ in range(100):
        if ctrls:
            aim_click(ctrls, ctrls[0].cx_norm + 20, ctrls[0].cy_norm + 5, target=ctrls[0].name, phys_w=1366, phys_h=768)
    aim_us = ((time.monotonic() - t2) * 1_000_000.0) / 100.0

    shutdown_fast_uia()

    py_rate = (py_count * 1000.0 / py_ms) if py_ms > 0 else 0.0
    warm_rate = (warm_count * 1000.0 / warm_ms) if warm_ms > 0 else 0.0
    print(f"Python COM UIA:      {py_ms:7.1f} ms  ({py_count:3d} elements · {py_rate:5.1f} el/s)")
    print(f"C# UIA worker cold:  {cold_ms:7.1f} ms  ({len(cold or []):3d} elements)")
    print(f"C# UIA worker warm:  {warm_ms:7.1f} ms  ({warm_count:3d} elements · {warm_rate:5.1f} el/s)")
    if py_rate > 0:
        print(f"Element throughput:  {warm_rate / py_rate:7.1f}x faster ({warm_count} vs {py_count} found)")
    print(f"Local aim() snap:    {aim_us:7.1f} us/call  (replaces ~600-2000 ms zoom-crop HTTP call!)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
