"""Floating Mini-Dock (#14) and Live Caption Bubble (#2)."""

from __future__ import annotations

from typing import Callable

from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from .theme import make_app_pixmap
from .win_platform import exclude_from_capture

MODE_DOT_COLORS = {
    "dry-run": "#818CF8",
    "background": "#34D399",
    "drive": "#38BDF8",
    "guide": "#F5A623",
}


class MiniDock(QWidget):
    """Tiny draggable always-on-top translucent pill parked at screen edge."""

    def __init__(
        self,
        on_open_popover: Callable[[], None],
        on_toggle_mic: Callable[[], None],
        on_stop: Callable[[], None],
    ) -> None:
        super().__init__(None)
        self.on_open_popover = on_open_popover
        self.on_toggle_mic = on_toggle_mic
        self.on_stop = on_stop
        self._drag_pos: QPoint | None = None
        self._mode = "drive"
        self._level = 0.0

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)

        pill = QFrame()
        pill.setStyleSheet(
            "QFrame { background-color: rgba(8,9,12,236); border: 1px solid #38BDF8; border-radius: 20px; }"
        )
        outer.addWidget(pill)

        row = QHBoxLayout(pill)
        row.setContentsMargins(8, 4, 8, 4)
        row.setSpacing(6)

        self.dot = QLabel("●")
        self.dot.setStyleSheet("color: #38BDF8; font-size: 11px; border: none; background: transparent;")
        self.dot.setToolTip("Drag to move Zero Mini-Dock")
        row.addWidget(self.dot)

        self.open_btn = QPushButton("")
        self.open_btn.setFixedSize(28, 28)
        self.open_btn.setToolTip("Open Zero")
        from PySide6.QtGui import QIcon
        from PySide6.QtCore import QSize
        self.open_btn.setIcon(QIcon(make_app_pixmap("idle", 28)))
        self.open_btn.setIconSize(QSize(24, 24))
        self.open_btn.setStyleSheet(
            "QPushButton { background: transparent; border: none; padding: 0; border-radius: 14px; }"
            "QPushButton:hover { background: rgba(56,189,248,0.22); }"
        )
        self.open_btn.clicked.connect(self.on_open_popover)
        row.addWidget(self.open_btn)

        self.mic_btn = QPushButton("🎤")
        self.mic_btn.setFixedSize(28, 26)
        self.mic_btn.setToolTip("Toggle Mic")
        self.mic_btn.setStyleSheet(
            "QPushButton { background: #212530; border: 1px solid #2C313F; border-radius: 13px; padding: 0; font-size: 12px; }"
            "QPushButton:hover { border-color: #34C77B; }"
        )
        self.mic_btn.clicked.connect(self.on_toggle_mic)
        row.addWidget(self.mic_btn)

        self.stop_btn = QPushButton("■")
        self.stop_btn.setFixedSize(26, 26)
        self.stop_btn.setToolTip("Emergency Stop (Esc×2)")
        self.stop_btn.setStyleSheet(
            "QPushButton { background: rgba(240,86,101,0.22); border: 1px solid rgba(240,86,101,0.5); border-radius: 13px; color: #F05665; padding: 0; font-size: 10px; font-weight: 700; }"
            "QPushButton:hover { background: #F05665; color: white; }"
        )
        self.stop_btn.clicked.connect(self.on_stop)
        row.addWidget(self.stop_btn)

        self.adjustSize()
        scr = self.screen()
        if scr:
            geo = scr.availableGeometry()
            self.move(geo.right() - self.width() - 18, geo.top() + 18)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        try:
            exclude_from_capture(int(self.winId()))
        except Exception:
            pass

    def set_state(self, mode: str, listening: bool = False, level: float = 0.0) -> None:
        self._mode = mode
        self._level = max(0.0, min(1.0, level))
        col = "#34C77B" if listening and self._level > 0.08 else MODE_DOT_COLORS.get(mode, "#5B8CFF")
        self.dot.setStyleSheet(f"color: {col}; font-size: 13px; border: none; background: transparent;")
        self.mic_btn.setStyleSheet(
            "QPushButton { background: #34C77B; border: none; border-radius: 13px; padding: 0; font-size: 12px; }"
            if listening
            else "QPushButton { background: #212530; border: 1px solid #2C313F; border-radius: 13px; padding: 0; font-size: 12px; }"
        )

    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)

    def mouseReleaseEvent(self, _event) -> None:
        self._drag_pos = None


class CaptionBubble(QWidget):
    """Subtle floating live caption showing what Freefall just heard + instant Cancel."""

    def __init__(self, on_cancel: Callable[[], None]) -> None:
        super().__init__(None)
        self.on_cancel = on_cancel
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        outer = QHBoxLayout(self)
        outer.setContentsMargins(4, 4, 4, 4)

        card = QFrame()
        card.setStyleSheet(
            "QFrame { background-color: rgba(17,19,24,238); border: 1px solid #5B8CFF; border-radius: 14px; }"
        )
        outer.addWidget(card)

        row = QHBoxLayout(card)
        row.setContentsMargins(14, 8, 10, 8)
        row.setSpacing(10)

        self.label = QLabel("")
        self.label.setStyleSheet("color: #F2F4F8; font-size: 12.5px; font-weight: 500; border: none; background: transparent;")
        self.label.setMaximumWidth(460)
        self.label.setWordWrap(True)
        row.addWidget(self.label)

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setFixedHeight(24)
        self.cancel_btn.setStyleSheet(
            "QPushButton { background: rgba(240,86,101,0.2); border: 1px solid #F05665; border-radius: 8px; color: #F05665; font-size: 11px; padding: 0 8px; }"
            "QPushButton:hover { background: #F05665; color: white; }"
        )
        self.cancel_btn.clicked.connect(self._cancel)
        row.addWidget(self.cancel_btn)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self.hide)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        try:
            exclude_from_capture(int(self.winId()))
        except Exception:
            pass

    def show_caption(self, text: str, duration_ms: int = 2800, show_cancel: bool = True) -> None:
        self.label.setText(text[:160])
        self.cancel_btn.setVisible(show_cancel)
        self.adjustSize()
        scr = self.screen()
        if scr:
            geo = scr.availableGeometry()
            self.move(geo.center().x() - self.width() // 2, geo.bottom() - self.height() - 26)
        self.show()
        self.raise_()
        self._hide_timer.start(max(900, duration_ms))

    def _cancel(self) -> None:
        self._hide_timer.stop()
        self.hide()
        self.on_cancel()
