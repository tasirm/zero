"""Quick numbered disambiguation overlay ('show numbers' -> 'click 3').

Lighter and faster than ScreenMapOverlay: places compact non-overlapping numbered pills
(1..48) beside controls so labels stay readable, auto-expiring after 20 seconds.
"""

from __future__ import annotations

import re
from typing import Any, Callable, Optional

from PySide6.QtCore import QRect, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .win_platform import exclude_from_capture, make_window_click_through, virtual_screen_rect

MAX_BADGES = 48
BADGE_HALF = 13
_WORDS = [
    "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
    "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
    "eighteen", "nineteen",
]
for _tens in ("twenty", "thirty", "forty"):
    _WORDS.append(_tens)
    _WORDS.extend(f"{_tens} {_WORDS[i]}" for i in range(1, 10))


def _num_from_token(val: str) -> int:
    clean = re.sub(r"[-]+", " ", (val or "").strip().lower()).strip()
    if re.match(r"^[1-9]\d?$", clean):
        n = int(clean)
        return n if 1 <= n <= MAX_BADGES else 0
    if clean in _WORDS:
        n = _WORDS.index(clean)
        return n if 1 <= n <= MAX_BADGES else 0
    return 0


def parse_number_command(raw_text: str, active: bool = False) -> Optional[str | int]:
    """Parse 'show numbers', 'hide numbers', 'click 3', 'click twenty one'.

    Returns 'show' | 'hide' | int(1..48) | 0 (invalid when active) | None (not a number cmd).
    """
    text = (raw_text or "").strip().lower().rstrip("?.!।")
    text = re.sub(r"^(?:please|zara|bhai)\s+", "", text)
    if re.match(r"^(?:scan\s+(?:this\s+|the\s+)?screen\s+(?:and\s+)?)?show\s+(?:me\s+)?(?:the\s+)?numbers$", text):
        return "show"
    if re.match(r"^hide\s+(?:the\s+)?numbers$", text):
        return "hide"
    m = re.match(r"^(?:click|tap|press|select)\s+(?:number\s+)?(.+)$", text)
    if not m:
        return 0 if (active and text == "click") else None
    num = _num_from_token(m.group(1))
    if num:
        return num
    if active or re.match(r"^(?:number\b|\d)", m.group(1).strip()):
        return 0
    return None


def layout_badges(
    controls: list[dict[str, Any]],
    bounds: tuple[int, int, int, int],
    max_badges: int = MAX_BADGES,
) -> list[dict[str, Any]]:
    """Compute non-overlapping badge centers beside controls in physical desktop pixels."""
    bx, by, bw, bh = bounds
    right_lim, bottom_lim = bx + bw, by + bh
    ordered = sorted(controls, key=lambda c: (c["rect"][1], c["rect"][0]))
    rects = [tuple(int(v) for v in c["rect"]) for c in ordered]
    placed_pts: list[tuple[int, int]] = []
    out: list[dict[str, Any]] = []

    def _crowded(x: int, y: int) -> bool:
        return any(abs(x - px) < 30 and abs(y - py) < 28 for px, py in placed_pts)

    def _free(x: int, y: int) -> bool:
        if x < bx + BADGE_HALF + 2 or y < by + BADGE_HALF + 2:
            return False
        if x > right_lim - BADGE_HALF - 2 or y > bottom_lim - BADGE_HALF - 2:
            return False
        if _crowded(x, y):
            return False
        for r1, r2, r3, r4 in rects:
            if x + BADGE_HALF > r1 and x - BADGE_HALF < r3 and y + BADGE_HALF > r2 and y - BADGE_HALF < r4:
                return False
        return True

    for ctrl, (r1, r2, r3, r4) in zip(ordered, rects):
        if len(out) >= max_badges:
            break
        mid_y = (r2 + r4) // 2
        mid_x = (r1 + r3) // 2
        candidates = [
            (r1 - BADGE_HALF - 4, mid_y),
            (r3 + BADGE_HALF + 4, mid_y),
            (mid_x, r4 + BADGE_HALF + 3),
            (mid_x, r2 - BADGE_HALF - 3),
        ]
        chosen = next((pt for pt in candidates if _free(*pt)), None)
        if chosen is None:
            fb = (
                max(bx + BADGE_HALF + 2, min(right_lim - BADGE_HALF - 2, r1 + 4)),
                max(by + BADGE_HALF + 2, min(bottom_lim - BADGE_HALF - 2, r2 + 4)),
            )
            if _crowded(*fb):
                continue
            chosen = fb
        placed_pts.append(chosen)
        out.append({
            "num": len(out) + 1,
            "bx": chosen[0],
            "by": chosen[1],
            "cx": mid_x,
            "cy": mid_y,
            "rect": (r1, r2, r3, r4),
            "name": str(ctrl.get("name") or ""),
            "role": str(ctrl.get("role") or ""),
        })
    return out


class NumbersOverlay(QWidget):
    """Click-through, capture-excluded floating numbered pills (auto-expires after 20s)."""

    def __init__(self, on_expire: Optional[Callable[[], None]] = None) -> None:
        super().__init__(None)
        self._on_expire = on_expire
        self._badges: list[dict[str, Any]] = []
        self._expire_timer = QTimer(self)
        self._expire_timer.setSingleShot(True)
        self._expire_timer.timeout.connect(self._expired)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

    @property
    def active(self) -> bool:
        return bool(self._badges)

    def show_badges(self, controls: list[dict[str, Any]], ttl_ms: int = 20000) -> list[dict[str, Any]]:
        vx, vy, vw, vh = virtual_screen_rect()
        self._badges = layout_badges(controls, (vx, vy, vw, vh))
        if not self._badges:
            self.hide()
            return []
        self.setGeometry(vx, vy, vw, vh)
        self.show()
        try:
            hwnd = int(self.winId())
            make_window_click_through(hwnd)
            exclude_from_capture(hwnd)
        except Exception:
            pass
        self._expire_timer.start(max(3000, int(ttl_ms)))
        self.update()
        return list(self._badges)

    def get_badge(self, number: int) -> Optional[dict[str, Any]]:
        if 1 <= number <= len(self._badges):
            return self._badges[number - 1]
        return None

    def clear_badges(self) -> None:
        self._expire_timer.stop()
        self._badges = []
        self.hide()

    def _expired(self) -> None:
        self.clear_badges()
        if self._on_expire:
            self._on_expire()

    def paintEvent(self, _event) -> None:
        if not self._badges:
            return
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        font = QFont("Segoe UI", 9, QFont.Weight.Bold)
        p.setFont(font)
        ox, oy = self.geometry().x(), self.geometry().y()
        for b in self._badges:
            x, y = b["bx"] - ox, b["by"] - oy
            rect = QRect(x - BADGE_HALF, y - BADGE_HALF + 2, BADGE_HALF * 2, BADGE_HALF * 2 - 4)
            p.setPen(QPen(QColor("#D2F56A"), 1.6))
            p.setBrush(QColor(11, 17, 16, 232))
            p.drawRoundedRect(rect, 6, 6)
            p.setPen(QColor("#D2F56A"))
            p.drawText(rect, Qt.AlignmentFlag.AlignCenter, str(b["num"]))
        p.end()
