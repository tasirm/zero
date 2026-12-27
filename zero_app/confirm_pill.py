"""Floating always-on-top confirmation pill with Cancel / Now buttons and countdown bar."""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QCheckBox, QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QVBoxLayout, QWidget


class ConfirmPill(QWidget):
    """Non-intrusive safety confirmation card shown before risky actions."""

    # Approvals are ignored for this long after the card appears, so a
    # synthetic/agent click racing the card can never self-approve.
    ARM_DELAY_MS = 700

    def __init__(self, on_reply: Callable[..., None]) -> None:
        super().__init__(None)
        self.on_reply = on_reply
        self._confirm_id: Optional[str] = None
        self._shown_at_ms = 0
        self._total_s = 30
        self._remaining = 30

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedWidth(420)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        card = QFrame()
        card.setObjectName("ConfirmCard")
        outer.addWidget(card)

        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        header = QLabel("SAFETY CHECK · APPROVAL REQUIRED")
        header.setStyleSheet("color: #F5A623; font-size: 11px; font-weight: 700; letter-spacing: 0.6px;")
        layout.addWidget(header)

        self.summary_label = QLabel("")
        self.summary_label.setWordWrap(True)
        self.summary_label.setStyleSheet("font-size: 13px; font-weight: 500;")
        layout.addWidget(self.summary_label)

        # Standing-rule learning: only shown when the action is learnable
        # (never for pay/delete/send/run/upload or other critical effects).
        self.remember_chk = QCheckBox("Always allow this in this app")
        self.remember_chk.setStyleSheet("color: #98A1B3; font-size: 12px;")
        self.remember_chk.setVisible(False)
        layout.addWidget(self.remember_chk)

        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(5)
        self.bar.setStyleSheet("QProgressBar::chunk { background-color: #F5A623; border-radius: 3px; }")
        layout.addWidget(self.bar)

        btn_row = QHBoxLayout()
        self.countdown_label = QLabel("30s")
        self.countdown_label.setStyleSheet("color: #98A1B3; font-size: 12px;")
        btn_row.addWidget(self.countdown_label)
        btn_row.addStretch()

        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.clicked.connect(lambda: self._decide(False))
        btn_row.addWidget(self.cancel_btn)

        self.allow_btn = QPushButton("Allow Now")
        self.allow_btn.setObjectName("PrimaryBtn")
        self.allow_btn.clicked.connect(lambda: self._decide(True))
        btn_row.addWidget(self.allow_btn)
        layout.addLayout(btn_row)

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._tick)

    def showEvent(self, event) -> None:
        super().showEvent(event)
        try:
            from .win_platform import exclude_from_capture
            exclude_from_capture(int(self.winId()))
        except Exception:
            pass

    def show_request(
        self, confirm_id: str, summary: str, countdown_s: int = 30,
        *, learnable: bool = False, learn_label: str = "",
    ) -> None:
        import time as _time

        self._shown_at_ms = int(_time.monotonic() * 1000)
        self._confirm_id = confirm_id
        self.remember_chk.setChecked(False)
        self.remember_chk.setVisible(bool(learnable))
        if learn_label:
            self.remember_chk.setText(learn_label)
        self._total_s = max(5, int(countdown_s))
        self._remaining = self._total_s
        self.summary_label.setText(summary)
        self.bar.setRange(0, self._total_s)
        self.bar.setValue(self._total_s)
        self.countdown_label.setText(f"Auto-cancel in {self._remaining}s")

        scr = self.screen()
        if scr:
            geo = scr.availableGeometry()
            self.adjustSize()
            self.move(geo.center().x() - self.width() // 2, geo.top() + 34)
        self.show()
        self.raise_()
        self._timer.start()

    def _tick(self) -> None:
        self._remaining -= 1
        self.bar.setValue(max(0, self._remaining))
        self.countdown_label.setText(f"Auto-cancel in {max(0, self._remaining)}s")
        if self._remaining <= 0:
            self._decide(False)

    def _decide(self, approved: bool) -> None:
        # Human-only guard: ignore approvals inside the arming window.
        # (Cancel is always honoured instantly.)
        if approved and self._confirm_id:
            import time as _time

            if int(_time.monotonic() * 1000) - self._shown_at_ms < self.ARM_DELAY_MS:
                return
        self._timer.stop()
        cid = self._confirm_id
        remember = bool(approved and self.remember_chk.isVisible()
                        and self.remember_chk.isChecked())
        self._confirm_id = None
        self.hide()
        if cid:
            try:
                self.on_reply(cid, approved, remember)
            except TypeError:
                self.on_reply(cid, approved)
