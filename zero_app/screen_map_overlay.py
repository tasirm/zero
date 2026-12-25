"""Interactive click-to-inspect & click-to-act Screen Map overlay for Zero Desktop AI.

Features:
- Multi-monitor virtual desktop coverage (including negative X/Y offsets).
- Live search filter box + per-layer visibility toggles (DOM, UIA, Desktop, Taskbar, OCR, Icon).
- Click any box to open an inline Action Bar: Click, Double-Click, Right-Click, or Copy Assertion.
- Esc or right-click empty canvas to close immediately.
"""

from __future__ import annotations

from typing import Callable, Optional

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .screen_map import SceneElement
from .win_platform import virtual_screen_rect

_SOURCE_COLORS = {
    "dom": "#A78BFA",      # violet (exact Browser CDP)
    "uia": "#34D399",      # emerald
    "desktop": "#38BDF8",  # sky
    "taskbar": "#FBBF24",  # amber
    "ocr": "#D2F56A",      # acid lime
    "icon": "#FB7185",     # rose (unlabeled icon/template)
}
_LAYER_ORDER = ("dom", "uia", "desktop", "taskbar", "ocr", "icon")


class ScreenMapOverlay(QWidget):
    def __init__(
        self,
        on_selected: Optional[Callable[[SceneElement, str], None]] = None,
        on_action: Optional[Callable[[SceneElement, str], None]] = None,
    ) -> None:
        super().__init__(None)
        self.on_selected = on_selected
        self.on_action = on_action
        self._elements: list[SceneElement] = []
        self._hovered: Optional[SceneElement] = None
        self._selected: Optional[SceneElement] = None
        self._summary = ""
        self._filter_text = ""
        self._enabled_layers: set[str] = set(_LAYER_ORDER)

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.CrossCursor)

        # ---- Top interactive HUD bar ----
        self._toolbar = QFrame(self)
        self._toolbar.setCursor(Qt.CursorShape.ArrowCursor)
        self._toolbar.setStyleSheet(
            "QFrame { background: rgba(11,17,16,238); border-bottom: 1px solid rgba(210,245,106,0.35); }"
            "QLabel { color: #D2F56A; font-family: 'Segoe UI'; font-size: 11px; }"
            "QCheckBox { color: #E2E8F0; font-size: 11px; spacing: 4px; }"
            "QLineEdit { background: #14201E; color: #F8FAFC; border: 1px solid #334155; border-radius: 5px; padding: 3px 8px; font-size: 11px; }"
            "QPushButton { background: #1E293B; color: #E2E8F0; border: 1px solid #334155; border-radius: 5px; padding: 3px 8px; font-size: 11px; }"
            "QPushButton:hover { border-color: #D2F56A; color: #D2F56A; }"
        )
        tb_lay = QHBoxLayout(self._toolbar)
        tb_lay.setContentsMargins(12, 6, 12, 6)
        tb_lay.setSpacing(8)

        self._summary_lbl = QLabel("Screen Map")
        tb_lay.addWidget(self._summary_lbl)

        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Filter text, role, #id...")
        self.search_edit.setFixedWidth(210)
        self.search_edit.textChanged.connect(self._on_filter_changed)
        tb_lay.addWidget(self.search_edit)

        self.layer_checks: dict[str, QCheckBox] = {}
        for layer in _LAYER_ORDER:
            chk = QCheckBox(layer.upper())
            chk.setChecked(True)
            chk.setStyleSheet(f"QCheckBox {{ color: {_SOURCE_COLORS[layer]}; font-weight: 600; font-size: 11px; }}")
            chk.toggled.connect(lambda on, l=layer: self._toggle_layer(l, on))
            self.layer_checks[layer] = chk
            tb_lay.addWidget(chk)

        tb_lay.addStretch()
        self._hint_lbl = QLabel("Click box to inspect/act · Esc to close")
        self._hint_lbl.setStyleSheet("color: #94A3B8; font-size: 10.5px;")
        tb_lay.addWidget(self._hint_lbl)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        tb_lay.addWidget(close_btn)

        # ---- Floating inspector action bar (shown after clicking an element) ----
        self._inspector = QFrame(self)
        self._inspector.setCursor(Qt.CursorShape.ArrowCursor)
        self._inspector.setStyleSheet(
            "QFrame { background: rgba(11,17,16,244); border: 1px solid #D2F56A; border-radius: 8px; }"
            "QLabel { color: #F8FAFC; font-family: 'Segoe UI'; font-size: 11px; border: none; }"
            "QPushButton { background: #1E293B; color: #F8FAFC; border: 1px solid #475569; border-radius: 5px; padding: 4px 10px; font-size: 11px; font-weight: 600; }"
            "QPushButton:hover { border-color: #D2F56A; color: #D2F56A; }"
        )
        ins_lay = QVBoxLayout(self._inspector)
        ins_lay.setContentsMargins(10, 8, 10, 8)
        ins_lay.setSpacing(6)
        self._ins_title = QLabel("")
        self._ins_title.setWordWrap(True)
        ins_lay.addWidget(self._ins_title)
        act_row = QHBoxLayout()
        for label, verb in (("Click", "click"), ("Double-Click", "double"), ("Right-Click", "right"), ("Copy Assert", "copy")):
            btn = QPushButton(label)
            btn.clicked.connect(lambda _c=False, v=verb: self._trigger_selected(v))
            act_row.addWidget(btn)
        dismiss_btn = QPushButton("×")
        dismiss_btn.setFixedWidth(28)
        dismiss_btn.clicked.connect(self._hide_inspector)
        act_row.addWidget(dismiss_btn)
        ins_lay.addLayout(act_row)
        self._inspector.hide()

    def visible_elements(self) -> list[SceneElement]:
        q = self._filter_text.strip().lower()
        out: list[SceneElement] = []
        for el in self._elements:
            if el.source not in self._enabled_layers:
                continue
            if q:
                hay = f"#{el.id} {el.source} {el.role} {el.text} {el.selector}".lower()
                if q not in hay:
                    continue
            out.append(el)
        return out

    def _on_filter_changed(self, text: str) -> None:
        self._filter_text = text or ""
        self._update_summary()
        self.update()

    def _toggle_layer(self, layer: str, enabled: bool) -> None:
        if enabled:
            self._enabled_layers.add(layer)
        else:
            self._enabled_layers.discard(layer)
        self._update_summary()
        self.update()

    def _update_summary(self) -> None:
        vis = len(self.visible_elements())
        tot = len(self._elements)
        base = self._summary or f"Map: {tot} items"
        self._summary_lbl.setText(f"{base}  ({vis}/{tot} shown)" if vis != tot else base)

    def _hide_inspector(self) -> None:
        self._selected = None
        self._inspector.hide()
        self.update()

    def _format_assertion(self, el: SceneElement) -> str:
        sel = f' selector="{el.selector}"' if el.selector else ""
        return (
            f'assert el.source == "{el.source}" and el.rect == {el.rect}  '
            f'# #{el.id} {el.role}: "{el.text[:40]}" center=({el.cx}, {el.cy}) conf={el.confidence:.2f}{sel}'
        )

    def _trigger_selected(self, verb: str) -> None:
        el = self._selected
        if el is None:
            return
        assertion = self._format_assertion(el)
        if verb == "copy":
            cb = QGuiApplication.clipboard()
            if cb is not None:
                cb.setText(assertion)
            if self.on_selected:
                self.on_selected(el, assertion)
            self.close()
            return
        self.close()
        if self.on_action:
            self.on_action(el, verb)

    def show_map(self, elements: list[SceneElement], summary: str = "") -> None:
        self._elements = list(elements)
        self._hovered = None
        self._selected = None
        self._inspector.hide()
        self._summary = summary
        self.search_edit.blockSignals(True)
        self.search_edit.clear()
        self.search_edit.blockSignals(False)
        self._filter_text = ""
        vx, vy, vw, vh = virtual_screen_rect()
        self.setGeometry(vx, vy, vw, vh)
        self._toolbar.setGeometry(0, 0, vw, 44)
        self._update_summary()
        self.show()
        self.raise_()
        self.activateWindow()
        self.update()

    def _hit_test(self, pos: QPoint) -> Optional[SceneElement]:
        if pos.y() <= 46:
            return None
        px = pos.x() + self.geometry().x()
        py = pos.y() + self.geometry().y()
        hits = [
            el for el in self.visible_elements()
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
            if hit is not None:
                self._hint_lbl.setText(
                    f"#{hit.id} [{hit.source.upper()} · {hit.role}] {hit.text[:28]} @ ({hit.cx},{hit.cy}) · {int(hit.confidence * 100)}%"
                )
            else:
                self._hint_lbl.setText("Click box to inspect/act · Esc to close")
            self.update()

    def mousePressEvent(self, event) -> None:
        pos = event.position().toPoint()
        if event.button() == Qt.MouseButton.RightButton:
            self.close()
            return
        if pos.y() <= 44:
            return
        hit = self._hit_test(pos)
        if hit is not None:
            self._selected = hit
            sel_line = f"\nselector: {hit.selector}" if hit.selector else ""
            self._ins_title.setText(
                f"#{hit.id} [{hit.source.upper()} · {hit.role}] \"{hit.text[:56]}\"\n"
                f"rect={hit.rect}  center=({hit.cx}, {hit.cy})  conf={hit.confidence:.2f}{sel_line}"
            )
            self._inspector.adjustSize()
            iw = max(360, self._inspector.sizeHint().width())
            ih = self._inspector.sizeHint().height()
            ix = min(max(12, pos.x() + 12), max(12, self.width() - iw - 12))
            iy = min(max(52, pos.y() + 12), max(52, self.height() - ih - 12))
            self._inspector.setGeometry(ix, iy, iw, ih)
            self._inspector.show()
            self._inspector.raise_()
            self.update()
        else:
            self._hide_inspector()

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key.Key_Escape:
            if self._inspector.isVisible():
                self._hide_inspector()
            else:
                self.close()
        elif event.key() == Qt.Key.Key_Return and self._selected is not None:
            self._trigger_selected("click")

    def paintEvent(self, _event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.fillRect(self.rect(), QColor(8, 12, 11, 90))

        font_tag = QFont("Consolas", 8, QFont.Weight.DemiBold)
        p.setFont(font_tag)

        ox, oy = self.geometry().x(), self.geometry().y()
        for el in self.visible_elements():
            x1, y1, x2, y2 = el.rect[0] - ox, el.rect[1] - oy, el.rect[2] - ox, el.rect[3] - oy
            col = QColor(_SOURCE_COLORS.get(el.source, "#38BDF8"))
            is_hi = (self._hovered is el) or (self._selected is el)
            pen = QPen(col, 2.8 if is_hi else 1.2)
            p.setPen(pen)
            p.setBrush(QColor(col.red(), col.green(), col.blue(), 54 if is_hi else 12))
            p.drawRect(QRect(x1, y1, max(1, x2 - x1), max(1, y2 - y1)))
            if is_hi or el.id <= 40 or self._filter_text:
                tag = f"#{el.id}"
                tw = len(tag) * 7 + 8
                p.fillRect(x1, max(44, y1 - 14), tw, 14, QColor(11, 17, 16, 228))
                p.setPen(col)
                p.drawText(x1 + 4, max(54, y1 - 3), tag)
        p.end()
