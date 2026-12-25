"""Interactive click-to-inspect Screen Map overlay for Zero Desktop AI.

Triggered by the 'Map' button or saying 'inspect screen':
- Displays every detected UIA, Desktop, Taskbar, and OCR element color-coded by source.
- Hovering highlights an element and displays its exact pixel rect & center.
- Clicking copies a pytest-friendly assertion to clipboard and reports full metadata.
- Press Esc or right-click to dismiss immediately.
"""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import QWidget

from .screen_map import SceneElement
from .win_platform import virtual_screen_rect

_SOURCE_COLORS = {
    "uia": "#34D399",      # emerald
    "desktop": "#38BDF8",  # sky
    "taskbar": "#FBBF24",  # amber
    "ocr": "#D2F56A",      # acid lime
}


class ScreenMapOverlay(QWidget):
    def __init__(self, on_selected: Optional[Callable[[SceneElement, str], None]] = None) -> None:
        super().__init__(None)
        self.on_selected = on_selected
        self._elements: list[SceneElement] = []
        self._hovered: Optional[SceneElement] = None
        self._summary = ""

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)

    def show_map(self, elements: list[SceneElement], summary: str = "") -> None:
        self._elements = list(elements)
        self._hovered = None
        self._summary = summary
        vx, vy, vw, vh = virtual_screen_rect()
        self.setGeometry(vx, vy, vw, vh)
        self.show()
        self.raise_()
        self.activateWindow()
        self.update()

    def _hit_test(self, pos: QPoint) -> Optional[SceneElement]:
        # Convert overlay-local coordinates into physical virtual-desktop coordinates
        px = pos.x() + self.geometry().x()
        py = pos.y() + self.geometry().y()
        hits = [
            el for el in self._elements
            if el.rect[0] <= px <= el.rect[2] and el.rect[1] <= py <= el.rect[3]
        ]
        if not hits:
            return None
        hits.sort(key=lambda e: e.area)
        return hits[0]

    def mouseMoveEvent(self, event) -> None:
        hit = self._hit_test(event.position().toPoint())
        if hit is not self._hovered:
            self._hovered = hit
            self.update()

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.RightButton:
            self.close()
            return
        hit = self._hit_test(event.position().toPoint())
        if hit is not None:
            assertion = (
                f'assert el.source == "{hit.source}" and el.rect == {hit.rect}  '
                f'# #{hit.id} {hit.role}: "{hit.text[:40]}" center=({hit.cx}, {hit.cy})'
            )
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.setText(assertion)
            if self.on_selected:
                self.on_selected(hit, assertion)
            self.close()
        else:
            self.close()

    def keyPressEvent(self, event) -> None:
        if event.key() in (Qt.Key.Key_Escape, Qt.Key.Key_Q, Qt.Key.Key_Return):
            self.close()

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), QColor(8, 12, 11, 95))

        font_tag = QFont("Consolas", 8, QFont.Weight.DemiBold)
        font_hud = QFont("Segoe UI", 10, QFont.Weight.DemiBold)
        p.setFont(font_tag)

        ox, oy = self.geometry().x(), self.geometry().y()
        for el in self._elements:
            x1, y1, x2, y2 = el.rect[0] - ox, el.rect[1] - oy, el.rect[2] - ox, el.rect[3] - oy
            col = QColor(_SOURCE_COLORS.get(el.source, "#38BDF8"))
            is_hov = self._hovered is el
            pen = QPen(col, 2.5 if is_hov else 1.2)
            p.setPen(pen)
            p.setBrush(QColor(col.red(), col.green(), col.blue(), 46 if is_hov else 12))
            p.drawRect(QRect(x1, y1, max(1, x2 - x1), max(1, y2 - y1)))
            if is_hov or el.id <= 40:
                tag = f"#{el.id}"
                tw = len(tag) * 7 + 8
                p.fillRect(x1, max(0, y1 - 14), tw, 14, QColor(11, 17, 16, 225))
                p.setPen(col)
                p.drawText(x1 + 4, max(10, y1 - 3), tag)

        # Top HUD bar
        bar_h = 44
        p.fillRect(0, 0, self.width(), bar_h, QColor(11, 17, 16, 232))
        p.setFont(font_hud)
        p.setPen(QColor("#D2F56A"))
        info = self._summary or f"{len(self._elements)} elements detected"
        if self._hovered is not None:
            h = self._hovered
            info = (
                f"#{h.id} [{h.source.upper()} · {h.role}] \"{h.text[:44]}\"   "
                f"rect={h.rect}   center=({h.cx}, {h.cy})   — Click to copy assertion"
            )
        else:
            info += "   —   Click any box to inspect & copy coordinates · Esc / Right-click to close"
        p.drawText(16, 27, info)
        p.end()
