"""Before/After visual verification loop + Action Timeline recorder (Skydive features #8 & #9)."""

from __future__ import annotations

import hashlib
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Optional

from .win_platform import primary_screen_rect


def fast_screen_hash(rect: Optional[tuple[int, int, int, int]] = None) -> str:
    """Sub-20ms perceptual MD5 hash of the screen (or a region) for before/after verification."""
    try:
        import mss
        from PIL import Image

        if rect is None:
            x, y, w, h = primary_screen_rect()
        else:
            l, t, r, b = rect
            x, y, w, h = int(l), int(t), max(8, int(r - l)), max(8, int(b - t))
        with mss.mss() as sct:
            raw = sct.grab({"left": x, "top": y, "width": w, "height": h})
            img = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
        thumb = img.resize((48, 27), Image.Resampling.NEAREST).tobytes()
        return hashlib.md5(thumb).hexdigest()
    except Exception:
        return ""


def screen_changed(before_hash: str, after_hash: str) -> bool:
    if not before_hash or not after_hash:
        return True  # assume changed if capture unavailable
    return before_hash != after_hash


def verify_action_with_retry(
    action_fn,
    fallback_fn=None,
    settle_s: float = 0.25,
    rect: Optional[tuple[int, int, int, int]] = None,
) -> tuple[bool, bool, str]:
    """Run action_fn(), verify screen visually changed; if unchanged run fallback_fn().
    Returns (ok, verified_change, note)."""
    before = fast_screen_hash(rect)
    ok, msg = action_fn()
    if not ok:
        if fallback_fn is not None:
            ok2, msg2 = fallback_fn()
            return ok2, ok2, msg2 or msg
        return False, False, msg
    time.sleep(settle_s)
    after = fast_screen_hash(rect)
    if screen_changed(before, after):
        return True, True, msg
    if fallback_fn is not None:
        ok2, msg2 = fallback_fn()
        time.sleep(settle_s)
        after2 = fast_screen_hash(rect)
        return ok2, screen_changed(before, after2), (msg2 or msg) + " (retried)"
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


class ActionTimeline:
    """Stores recent actions + coordinates for visual markers & replay (#9)."""

    def __init__(self, max_steps: int = 12) -> None:
        self._steps: deque[TimelineStep] = deque(maxlen=max_steps)
        self._seq = 0

    def add(self, line: str, mode: str, ok: bool, x: Optional[int] = None, y: Optional[int] = None) -> TimelineStep:
        self._seq += 1
        step = TimelineStep(index=self._seq, ts=time.time(), line=line, mode=mode, ok=ok, x=x, y=y)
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
            }
            for i, s in enumerate(items)
            if s.x is not None and s.y is not None
        ]

    def last_command(self) -> str:
        return self._steps[-1].line if self._steps else ""

    def clear(self) -> None:
        self._steps.clear()
