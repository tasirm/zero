"""Perceptual visual verification (MAD diff) + Action Timeline recorder."""

from __future__ import annotations

import hashlib
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Optional

from PIL import Image

from .win_platform import monitor_rect_for_window, primary_screen_rect


def _mss_cls():
    import mss  # type: ignore

    return getattr(mss, "MSS", mss.mss)


def compute_thumb(img: Image.Image, size: tuple[int, int] = (48, 27), mask_clock: bool = True) -> bytes:
    """Return compact grayscale thumbnail bytes, optionally masking the bottom-right taskbar clock."""
    gray = img.convert("L").resize(size, Image.Resampling.BILINEAR)
    raw = bytearray(gray.tobytes())
    if mask_clock:
        w, h = size
        # Mask bottom-right 18% x 12% so ticking taskbar clock never triggers false screen diffs
        x0 = int(w * 0.82)
        y0 = int(h * 0.88)
        for y in range(y0, h):
            row_off = y * w
            for x in range(x0, w):
                raw[row_off + x] = 0
    return bytes(raw)


def perceptual_diff(before_thumb: bytes, after_thumb: bytes) -> float:
    """Mean absolute pixel intensity difference [0..255] between two thumbnails."""
    if not before_thumb or not after_thumb or len(before_thumb) != len(after_thumb):
        return 255.0
    total = sum(abs(a - b) for a, b in zip(before_thumb, after_thumb))
    return total / float(len(before_thumb))


def fast_screen_thumb(rect: Optional[tuple[int, int, int, int]] = None, hwnd: int = 0) -> bytes:
    """Sub-20ms grayscale thumbnail for perceptual before/after verification on the right monitor."""
    try:
        if rect is None:
            x, y, w, h = monitor_rect_for_window(hwnd) if hwnd else primary_screen_rect()
        else:
            l, t, r, b = rect
            x, y, w, h = int(l), int(t), max(8, int(r - l)), max(8, int(b - t))
        with _mss_cls()() as sct:
            raw = sct.grab({"left": x, "top": y, "width": w, "height": h})
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        return compute_thumb(img, mask_clock=(rect is None))
    except Exception:
        return b""


def fast_screen_hash(rect: Optional[tuple[int, int, int, int]] = None) -> str:
    """Legacy-compatible digest helper backed by clock-masked grayscale thumbnail."""
    thumb = fast_screen_thumb(rect)
    return hashlib.md5(thumb).hexdigest() if thumb else ""


def screen_changed(before: str | bytes, after: str | bytes, threshold: float = 1.8) -> bool:
    """Return True when the screen visually changed beyond small cursor-blink / clock noise."""
    if not before or not after:
        return True
    if isinstance(before, (bytes, bytearray)) and isinstance(after, (bytes, bytearray)):
        return perceptual_diff(bytes(before), bytes(after)) >= threshold
    return before != after


def verify_action_with_retry(
    action_fn,
    fallback_fn=None,
    settle_s: float = 0.25,
    rect: Optional[tuple[int, int, int, int]] = None,
    threshold: float = 1.6,
) -> tuple[bool, bool, str]:
    """Run action_fn(), verify perceptual screen change; if unchanged run fallback_fn()."""
    before = fast_screen_thumb(rect)
    ok, msg = action_fn()
    if not ok:
        if fallback_fn is not None:
            ok2, msg2 = fallback_fn()
            return ok2, ok2, msg2 or msg
        return False, False, msg
    time.sleep(settle_s)
    after = fast_screen_thumb(rect)
    if screen_changed(before, after, threshold=threshold):
        return True, True, msg
    if fallback_fn is not None:
        ok2, msg2 = fallback_fn()
        time.sleep(settle_s)
        after2 = fast_screen_thumb(rect)
        return ok2, screen_changed(before, after2, threshold=threshold), (msg2 or msg) + " (retried)"
    return True, False, msg + " (no visible change)"


@dataclass
class TimelineStep:
    index: int
    ts: float
    line: str
    mode: str
    ok: bool
    x: Optional[int] = None
    y: Optional[int] = None
    source: str = ""


class ActionTimeline:
    """Stores recent actions + exact coordinates for visual markers & replay."""

    def __init__(self, max_steps: int = 16) -> None:
        self._steps: deque[TimelineStep] = deque(maxlen=max_steps)
        self._seq = 0

    def add(
        self,
        line: str,
        mode: str,
        ok: bool,
        x: Optional[int] = None,
        y: Optional[int] = None,
        source: str = "",
    ) -> TimelineStep:
        self._seq += 1
        step = TimelineStep(index=self._seq, ts=time.time(), line=line, mode=mode, ok=ok, x=x, y=y, source=source)
        self._steps.append(step)
        return step

    def recent(self, limit: int = 6) -> list[dict[str, Any]]:
        items = list(self._steps)[-limit:]
        return [
            {
                "num": i + 1,
                "cx": s.x,
                "cy": s.y,
                "line": s.line,
                "mode": s.mode,
                "ok": s.ok,
                "source": s.source,
            }
            for i, s in enumerate(items)
            if s.x is not None and s.y is not None
        ]

    def recent_lines(self, limit: int = 8) -> list[tuple[str, str]]:
        return [(s.line, s.mode) for s in list(self._steps)[-limit:] if s.ok and s.line.strip().lower() != "done"]

    def last_command(self) -> str:
        return self._steps[-1].line if self._steps else ""

    def clear(self) -> None:
        self._steps.clear()
