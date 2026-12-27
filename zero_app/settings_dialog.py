"""Full tabbed Settings & Onboarding dialog: Models/$0 Guard, Encrypted API Keys,
Voice & Hotkeys, Safety & Privacy, Macros & Per-App Notes, Teach Mode, and
History/Latency."""

from __future__ import annotations

import datetime
import json
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizeGrip,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from .config import (
    CONFIG_DIR,
    AppConfig,
    MODEL_PRESETS,
    load_app_notes,
    load_history,
    save_app_notes,
)
from .credentials import _ensure_migrated, delete_key, get_key, key_pool, set_key
from .quota import QuotaGuard
from .teach_mode import (
    MappedRecorder,
    SkillPackageError,
    SkillStore,
    TeachRecorder,
    TeachWorkflow,
    export_skill,
    import_skill,
    import_skills,
    plan_replay,
    slugify,
)

# Tab indices (kept in one place so tray/popover/voice callers stay in sync).
TAB_MODELS = 0
TAB_KEYS = 1
TAB_VOICE = 2
TAB_SAFETY = 3
TAB_MACROS = 4
TAB_TEACH = 5
TAB_HISTORY = 6
TAB_DIAGNOSTICS = 7
TAB_ABOUT = 8


def left_aligned_geometry(available, size, margin: int = 12):
    """Geometry for a dialog flush to the left of a screen's available area.

    ``available`` is (x, y, width, height) of the screen's available
    geometry (taskbar excluded); ``size`` is the dialog's (width, height).
    Returns (x, y, width, height): left edge + ``margin``, vertically
    centred, size clamped so the dialog never goes off-screen (top-aligned
    with ``margin`` when taller than the available area).
    """
    ax, ay, aw, ah = (int(v) for v in available)
    w, h = (int(v) for v in size)
    margin = max(0, int(margin))
    w = max(1, min(w, aw - 2 * margin)) if aw > 2 * margin else max(1, aw)
    h = max(1, min(h, ah - 2 * margin)) if ah > 2 * margin else max(1, ah)
    x = ax + margin if aw > 2 * margin else ax
    if h >= ah - 2 * margin:
        y = ay + margin if ah > 2 * margin else ay
    else:
        y = ay + (ah - h) // 2
    return (x, y, w, h)


DEFAULT_WIDTH = 840
DEFAULT_HEIGHT = 720
SETTINGS_GEOMETRY_FILE = "settings_window.json"


def default_settings_geometry(available, remembered=None, margin: int = 12):
    """Default Settings geometry: left side, never full-height.

    Width ~840, height min(720, ~85% of available height) so there is
    always visible desktop above/below; vertically centred. A valid
    remembered (x, y, w, h) from a previous session wins, clamped into
    the available area and to the resize minimums.
    """
    ax, ay, aw, ah = (int(v) for v in available)
    margin = max(0, int(margin))
    if remembered:
        try:
            x, y, w, h = (int(v) for v in remembered)
            w = max(RESIZE_MIN_WIDTH, min(w, max(RESIZE_MIN_WIDTH, aw - 2 * margin)))
            h = max(RESIZE_MIN_HEIGHT, min(h, max(RESIZE_MIN_HEIGHT, ah - 2 * margin)))
            x = max(ax + margin, min(x, ax + aw - w - margin))
            y = max(ay + margin, min(y, ay + ah - h - margin))
            return (x, y, w, h)
        except Exception:
            pass
    w = min(DEFAULT_WIDTH, max(RESIZE_MIN_WIDTH, aw - 2 * margin))
    h = min(DEFAULT_HEIGHT, max(RESIZE_MIN_HEIGHT, int(ah * 0.85)))
    h = min(h, max(RESIZE_MIN_HEIGHT, ah - 2 * margin))
    x = ax + margin
    y = ay + max(margin, (ah - h) // 2)
    return (x, y, w, h)


def load_remembered_geometry(path=None):
    """Remembered Settings (x, y, w, h) from disk, or None."""
    try:
        target = Path(path) if path else CONFIG_DIR / SETTINGS_GEOMETRY_FILE
        data = json.loads(target.read_text(encoding="utf-8"))
        geo = tuple(int(data[k]) for k in ("x", "y", "width", "height"))
        return geo if geo[2] > 0 and geo[3] > 0 else None
    except Exception:
        return None


def save_remembered_geometry(geometry, path=None) -> None:
    """Persist Settings geometry (best-effort; never blocks closing)."""
    try:
        target = Path(path) if path else CONFIG_DIR / SETTINGS_GEOMETRY_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        x, y, w, h = (int(v) for v in geometry)
        target.write_text(json.dumps(
            {"x": x, "y": y, "width": w, "height": h}), encoding="utf-8")
    except Exception:
        pass


# ---------------- Easy resize from all sides (pure helpers) ----------------
RESIZE_MARGIN = 10
RESIZE_MIN_WIDTH = 700
RESIZE_MIN_HEIGHT = 500

_RESIZE_CURSORS = {
    "left": Qt.CursorShape.SizeHorCursor,
    "right": Qt.CursorShape.SizeHorCursor,
    "top": Qt.CursorShape.SizeVerCursor,
    "bottom": Qt.CursorShape.SizeVerCursor,
    "top-left": Qt.CursorShape.SizeFDiagCursor,
    "bottom-right": Qt.CursorShape.SizeFDiagCursor,
    "top-right": Qt.CursorShape.SizeBDiagCursor,
    "bottom-left": Qt.CursorShape.SizeBDiagCursor,
}


def resize_hit_zone(pos, size, margin: int = RESIZE_MARGIN):
    """Which edge/corner of a window ``pos`` is grabbing, or None.

    ``pos`` is (x, y) in window coordinates, ``size`` is (width, height).
    Corners win over edges. The grab band is ``margin`` px wide on every
    side — much more generous than the native frame border.
    """
    x, y = int(pos[0]), int(pos[1])
    w, h = int(size[0]), int(size[1])
    m = max(1, int(margin))
    if x < 0 or y < 0 or x >= w or y >= h:
        return None
    left, right = x < m, x >= w - m
    top, bottom = y < m, y >= h - m
    if top and left:
        return "top-left"
    if top and right:
        return "top-right"
    if bottom and left:
        return "bottom-left"
    if bottom and right:
        return "bottom-right"
    if left:
        return "left"
    if right:
        return "right"
    if top:
        return "top"
    if bottom:
        return "bottom"
    return None


def resized_geometry(start, zone, dx: int, dy: int,
                     min_width: int = RESIZE_MIN_WIDTH,
                     min_height: int = RESIZE_MIN_HEIGHT):
    """New (x, y, w, h) after dragging ``zone`` by (dx, dy) from ``start``.

    The opposite edge stays fixed; size is clamped to the minimums (when
    clamping a left/top drag, the fixed right/bottom edge does not move).
    """
    x, y, w, h = (int(v) for v in start)
    dx, dy = int(dx), int(dy)
    if zone in ("left", "top-left", "bottom-left"):
        new_w = max(min_width, w - dx)
        x = x + (w - new_w)
        w = new_w
    elif zone in ("right", "top-right", "bottom-right"):
        w = max(min_width, w + dx)
    if zone in ("top", "top-left", "top-right"):
        new_h = max(min_height, h - dy)
        y = y + (h - new_h)
        h = new_h
    elif zone in ("bottom", "bottom-left", "bottom-right"):
        h = max(min_height, h + dy)
    return (x, y, w, h)


@contextmanager
def minimized_popover(popover):
    """Hide Zero's main window while Settings is open, then restore it.

    Only restores when the popover was visible before — a deliberately
    hidden (tray-only) popover is never resurrected. Restoration happens
    even when the dialog raises.
    """
    was_visible = False
    try:
        was_visible = bool(popover is not None and popover.isVisible())
    except Exception:
        was_visible = False
    if was_visible:
        try:
            popover.hide()
        except Exception:
            was_visible = False
    try:
        yield was_visible
    finally:
        if was_visible:
            try:
                popover.show()
                popover.raise_()
                popover.activateWindow()
            except Exception:
                pass


class _TeachTabWidget(QWidget):
    """Teach tab that accepts drag-and-drop of .zero-skill / .zip files."""

    def __init__(self, on_drop_files=None) -> None:
        super().__init__()
        self._on_drop_files = on_drop_files
        self.setAcceptDrops(True)

    @staticmethod
    def _dropped_paths(event) -> list[str]:
        mime = event.mimeData()
        if not mime.hasUrls():
            return []
        return [u.toLocalFile() for u in mime.urls()
                if u.isLocalFile() and u.toLocalFile().lower().endswith(
                    (".zero-skill", ".zip"))]

    def dragEnterEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if self._dropped_paths(event):
            event.acceptProposedAction()

    def dropEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        paths = self._dropped_paths(event)
        if paths and self._on_drop_files is not None:
            event.acceptProposedAction()
            self._on_drop_files(paths)

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        # Forward drops landing on the wrapping scroll viewport.
        if event.type() == QEvent.Type.DragEnter:
            if self._dropped_paths(event):
                event.acceptProposedAction()
                return True
        elif event.type() == QEvent.Type.Drop:
            paths = self._dropped_paths(event)
            if paths and self._on_drop_files is not None:
                event.acceptProposedAction()
                self._on_drop_files(paths)
                return True
        return super().eventFilter(watched, event)



class _TapCaptureOverlay(QWidget):
    """Full-screen transparent overlay capturing mouse taps.

    Single mode: one tap (or Esc to cancel) closes the overlay.
    Multi mode: every tap adds a numbered marker and stays open until
    Enter, the on-screen Done button, or Esc — all three finish the
    session KEEPING the tapped points (delete steps afterwards in the
    list if needed). ``on_tap(x, y)`` may return a label string for the
    marker, or False/None to reject the tap (no marker is drawn).
    """

    def __init__(self, on_tap, on_cancel=None, multi: bool = False,
                 on_finish=None, markers=None) -> None:
        super().__init__(None)
        self._on_tap = on_tap
        self._on_cancel = on_cancel
        self._on_finish = on_finish
        self._multi = bool(multi)
        # markers: list of (x, y, label) in global coordinates
        self.markers: list[tuple[int, int, str]] = list(markers or [])
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        text = (
            "🎯 Multi-point: tap each spot — Enter / Done / Esc finishes "
            "and keeps the points"
            if self._multi else
            "🎯 Tap the exact spot to map  ·  Esc cancels")
        label = QLabel(text, self)
        label.setStyleSheet(
            "background: rgba(10,14,24,220); color: #F2F4F8; "
            "font-size: 16px; font-weight: 600; padding: 10px 18px; "
            "border-radius: 10px;")
        label.adjustSize()
        self._label = label
        self._done_btn = None
        if self._multi:
            btn = QPushButton("✓ Done", self)
            btn.setStyleSheet(
                "background: #2563EB; color: white; font-size: 15px; "
                "font-weight: 700; padding: 10px 22px; border-radius: 10px;")
            btn.adjustSize()
            btn.clicked.connect(self.finish)
            self._done_btn = btn
        self._update_counter()

    def _update_counter(self) -> None:
        if self._multi:
            base = ("🎯 Multi-point: tap each spot — Enter / Done / Esc "
                    "finishes and keeps the points")
            self._label.setText(f"{base}  ·  {len(self.markers)} tapped")
            self._label.adjustSize()

    def showEvent(self, event) -> None:  # noqa: N802
        screen = QApplication.primaryScreen()
        if screen is not None:
            geo = screen.virtualGeometry()
            self.setGeometry(geo)
            self._label.move(
                geo.x() + max(0, (geo.width() - self._label.width()) // 2),
                geo.y() + 24)
            if self._done_btn is not None:
                self._done_btn.move(
                    geo.x() + geo.width() - self._done_btn.width() - 24,
                    geo.y() + 24)
        super().showEvent(event)
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def paintEvent(self, event) -> None:  # noqa: N802
        from PySide6.QtGui import QColor, QFont, QPainter, QPen
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(56, 189, 248, 28))
        origin = self.geometry().topLeft()
        for i, (gx, gy, _label) in enumerate(self.markers, 1):
            cx, cy = gx - origin.x(), gy - origin.y()
            painter.setPen(QPen(QColor(37, 99, 235), 3))
            painter.setBrush(QColor(37, 99, 235, 220))
            painter.drawEllipse(cx - 16, cy - 16, 32, 32)
            painter.setPen(QColor(255, 255, 255))
            painter.setFont(QFont("Sans", 13, QFont.Weight.Bold))
            painter.drawText(cx - 16, cy - 16, 32, 32,
                             Qt.AlignmentFlag.AlignCenter, str(i))

    def finish(self) -> None:
        """End a multi-point session, keeping tapped points."""
        markers = list(self.markers)
        self.close()
        if self._on_finish is not None:
            self._on_finish(markers)
        elif self._on_cancel is not None:
            self._on_cancel()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        pos = event.globalPosition().toPoint()
        x, y = int(pos.x()), int(pos.y())
        if not self._multi:
            self.close()
            if self._on_tap is not None:
                self._on_tap(x, y)
            return
        result = self._on_tap(x, y) if self._on_tap is not None else None
        if result:
            label = result if isinstance(result, str) else f"Spot {len(self.markers) + 1}"
            self.markers.append((x, y, label))
            self._update_counter()
            self.update()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        key = event.key()
        if self._multi and key in (Qt.Key.Key_Return, Qt.Key.Key_Enter,
                                   Qt.Key.Key_Escape):
            # Esc finishes and KEEPS points in multi mode (documented in
            # the overlay banner); delete steps later if unwanted.
            self.finish()
        elif key == Qt.Key.Key_Escape:
            self.close()
            if self._on_cancel is not None:
                self._on_cancel()
        else:
            super().keyPressEvent(event)


class SettingsDialog(QDialog):
    def __init__(
        self,
        cfg: AppConfig,
        quota: QuotaGuard,
        on_save: Callable[[AppConfig, bool], None],
        initial_tab: int = 0,
        parent=None,
        diagnostics_fn: Callable[[], list[dict]] | None = None,
        on_repair_brain: Callable[[], None] | None = None,
        remote_url: str = "",
        routines_list: list[str] | None = None,
        on_delete_routine: Callable[[str], None] | None = None,
        on_test_calibration: Callable[[int, int], None] | None = None,
        on_rerun_task: Callable[[str], None] | None = None,
        skill_store_dir=None,
        on_run_skill: Callable[[list[str]], None] | None = None,
        geometry_path=None,
    ) -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.quota = quota
        self.on_save = on_save
        self._diagnostics_fn = diagnostics_fn
        self._on_repair_brain = on_repair_brain
        self._remote_url = remote_url
        self._routines_list = routines_list or []
        self._on_delete_routine = on_delete_routine
        self._on_test_calibration = on_test_calibration
        self._on_rerun_task = on_rerun_task
        self._skill_store_dir = skill_store_dir
        self._skill_store: SkillStore | None = None
        self._on_run_skill = on_run_skill
        self._mapped_recorder = MappedRecorder()
        self._tap_overlay = None
        self._positioned_once = False
        self._resize_zone = None
        self._resize_start_pos = None
        self._resize_start_geo = None
        self._multi_session = None
        self._geometry_path = geometry_path
        self._resize_grabbed = False
        self._key_inputs: dict[str, QLineEdit] = {}
        self._key_status: dict[str, QLabel] = {}

        self.setWindowTitle("Zero Settings")
        self.resize(DEFAULT_WIDTH, DEFAULT_HEIGHT)
        self.setMinimumSize(RESIZE_MIN_WIDTH, RESIZE_MIN_HEIGHT)
        self.setMouseTracking(True)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        self.tabs = QTabWidget()
        # Every tab scrolls: tab content minimum heights (Teach ~700px,
        # more under Windows scaling) must never force the dialog to
        # full screen height or block shrinking it.
        for builder, label in (
                (self._build_models_tab, "Models & $0"),
                (self._build_keys_tab, "API Keys"),
                (self._build_voice_tab, "Voice & Extras"),
                (self._build_safety_tab, "Safety & Privacy"),
                (self._build_macros_tab, "Macros & Notes"),
                (self._build_teach_tab, "Teach Mode"),
                (self._build_history_tab, "History & Latency"),
                (self._build_diagnostics_tab, "Diagnostics"),
                (self._build_about_tab, "About")):
            self.tabs.addTab(self._scroll_tab(builder()), label)
        self._diag_loaded = False
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self.tabs.setCurrentIndex(max(0, min(TAB_ABOUT, initial_tab)))
        if initial_tab == TAB_DIAGNOSTICS:
            self._populate_diagnostics()
        root.addWidget(self.tabs, 1)

        foot = QHBoxLayout()
        note = QLabel("Keys are encrypted in Windows Credential Manager · Never written to plaintext files.")
        note.setStyleSheet("color: #98A1B3; font-size: 11px;")
        foot.addWidget(note)
        foot.addStretch()
        cancel_btn = QPushButton("Cancel")
        cancel_btn.clicked.connect(self.reject)
        foot.addWidget(cancel_btn)
        save_btn = QPushButton("Save & Apply")
        save_btn.setObjectName("PrimaryBtn")
        save_btn.clicked.connect(self._save)
        foot.addWidget(save_btn)
        # Native bottom-right size grip as a reliable extra handle.
        self._size_grip = QSizeGrip(self)
        foot.addWidget(self._size_grip, 0,
                       Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignRight)
        root.addLayout(foot)
        # Easy resize: watch mouse on the dialog and every child so the
        # generous edge/corner grab bands work everywhere.
        self.installEventFilter(self)
        for child in self.findChildren(QWidget):
            child.setMouseTracking(True)
        # App-level filter: catches children created later (popups,
        # scroll viewports) that would otherwise eat edge mouse events.
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)

    @staticmethod
    def _scroll_tab(widget):
        """Wrap a tab page in a scroll area so it can shrink freely."""
        if isinstance(widget, QScrollArea):
            return widget
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        widget.setSizePolicy(QSizePolicy.Policy.Expanding,
                             QSizePolicy.Policy.Expanding)
        scroll.setWidget(widget)
        # Keep Teach Mode drag-and-drop working through the viewport.
        if widget.acceptDrops():
            scroll.setAcceptDrops(True)
            scroll.viewport().setAcceptDrops(True)
            scroll.viewport().installEventFilter(widget)
        return scroll

    def _persist_geometry(self) -> None:
        geo = self.geometry()
        save_remembered_geometry(
            (geo.x(), geo.y(), geo.width(), geo.height()),
            self._geometry_path)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self._persist_geometry()
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        super().closeEvent(event)

    def done(self, result) -> None:  # noqa: N802 (Qt naming)
        self._persist_geometry()
        super().done(result)

    # ---------------- Window placement: left side of screen ----------------
    def showEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().showEvent(event)
        if not self._positioned_once:
            self._positioned_once = True
            self._position_on_left()

    # ---------------- Easy resize from all sides ----------------
    def _dialog_pos(self, global_pos) -> tuple[int, int]:
        # Client-area coordinates via the client origin on screen.
        # geometry()/setGeometry() are client geometry (frame excluded),
        # so resize math must stay in client space — feeding frame
        # geometry back into setGeometry grows the window by the frame
        # thickness on every drag.
        origin = self.mapToGlobal(QPoint(0, 0))
        return (int(global_pos.x() - origin.x()),
                int(global_pos.y() - origin.y()))

    def _frame_size(self) -> tuple[int, int]:
        return (self.width(), self.height())

    def _apply_resize_cursor(self, zone) -> None:
        if zone:
            self.setCursor(_RESIZE_CURSORS[zone])
        else:
            self.unsetCursor()

    def _resize_press(self, global_pos) -> bool:
        zone = resize_hit_zone(self._dialog_pos(global_pos),
                               self._frame_size())
        if not zone:
            return False
        self._resize_zone = zone
        self._resize_start_pos = global_pos
        geo = self.geometry()
        self._resize_start_geo = (geo.x(), geo.y(), geo.width(), geo.height())
        self._apply_resize_cursor(zone)
        # Grab the mouse so move/release keep arriving even when the
        # pointer leaves the dialog or crosses child widgets.
        try:
            self.grabMouse()
            self._resize_grabbed = True
        except Exception:
            self._resize_grabbed = False
        return True

    def _resize_move(self, global_pos) -> bool:
        if self._resize_zone and self._resize_start_pos is not None:
            dx = int(global_pos.x() - self._resize_start_pos.x())
            dy = int(global_pos.y() - self._resize_start_pos.y())
            x, y, w, h = resized_geometry(
                self._resize_start_geo, self._resize_zone, dx, dy,
                self.minimumWidth(), self.minimumHeight())
            self.setGeometry(x, y, w, h)
            return True
        zone = resize_hit_zone(self._dialog_pos(global_pos),
                               self._frame_size())
        self._apply_resize_cursor(zone)
        return bool(zone)

    def _resize_release(self) -> bool:
        if not self._resize_zone:
            return False
        self._resize_zone = None
        self._resize_start_pos = None
        self._resize_start_geo = None
        if getattr(self, "_resize_grabbed", False):
            try:
                self.releaseMouse()
            except Exception:
                pass
            self._resize_grabbed = False
        self.unsetCursor()
        self._persist_geometry()
        return True

    def eventFilter(self, watched, event) -> bool:  # noqa: N802
        # App-level filter: only act on events inside this dialog
        # (or while a resize drag is grabbed), never other windows.
        if not self._resize_zone:
            if not self.isVisible():
                return super().eventFilter(watched, event)
            if watched is not self and not (
                    isinstance(watched, QWidget)
                    and self.isAncestorOf(watched)):
                return super().eventFilter(watched, event)
        etype = event.type()
        if etype in (QEvent.Type.MouseButtonPress,
                     QEvent.Type.MouseMove,
                     QEvent.Type.MouseButtonRelease):
            try:
                global_pos = event.globalPosition().toPoint()
            except Exception:
                return super().eventFilter(watched, event)
            if etype == QEvent.Type.MouseButtonPress:
                if event.button() == Qt.MouseButton.LeftButton and \
                        self._resize_press(global_pos):
                    return True
            elif etype == QEvent.Type.MouseMove:
                if self._resize_move(global_pos):
                    return True
            elif etype == QEvent.Type.MouseButtonRelease:
                if self._resize_release():
                    return True
        return super().eventFilter(watched, event)

    # ---------------- Hide while tapping mapped points ----------------
    def _hide_for_tap(self) -> None:
        """Settings disappears so the user can tap anywhere freely."""
        self.hide()

    def _restore_after_tap(self) -> None:
        """Settings reappears (same tab/form/geometry) after tapping."""
        self.show()
        self.raise_()
        self.activateWindow()
        if hasattr(self, "mapped_label_edit"):
            self.mapped_label_edit.setFocus()

    def _position_on_left(self) -> None:
        """Open flush to the left edge of the relevant screen.

        Screen choice: the parent window's screen (popover) when known,
        else the screen under the cursor, else the primary screen.
        Uses available geometry so the taskbar is respected, and clamps
        the dialog size so it never goes off-screen.
        """
        app = QApplication.instance()
        if app is None:
            return
        screen = None
        parent = self.parentWidget()
        if parent is not None:
            try:
                screen = parent.screen()
            except Exception:
                screen = None
        if screen is None:
            screen = app.screenAt(QCursor.pos())
        if screen is None:
            screen = app.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        remembered = load_remembered_geometry(self._geometry_path)
        x, y, w, h = default_settings_geometry(
            (avail.x(), avail.y(), avail.width(), avail.height()),
            remembered)
        self.setGeometry(x, y, w, h)

    # ---------------- Tab 0: Models & $0 Free-Tier Guard ----------------
    def _build_models_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(12)

        banner = QFrame()
        banner.setObjectName("SubCard")
        bl = QVBoxLayout(banner)
        bl.setContentsMargins(12, 10, 12, 10)
        btitle = QLabel("💡 Best $0 setup for your PC (i5-5300U · 8 GB RAM)")
        btitle.setStyleSheet("font-weight: 700; color: #34C77B;")
        bbody = QLabel(
            "Use Gemini 3.5 Flash-Lite (free AI Studio key) as primary + Gemini 3.1 Flash-Lite or OpenRouter Free as backup, "
            "with Strictly Free Mode ON and Decider set to Local. Heavy local Ollama models are too slow on 8 GB RAM."
        )
        bbody.setWordWrap(True)
        bbody.setStyleSheet("color: #98A1B3; font-size: 12px;")
        bl.addWidget(btitle)
        bl.addWidget(bbody)
        layout.addWidget(banner)

        form = QFormLayout()
        form.setSpacing(10)

        self.strict_free_chk = QCheckBox("Strictly Free Mode (block all paid models & paid deciders)")
        self.strict_free_chk.setChecked(self.cfg.strictly_free_mode)
        form.addRow("", self.strict_free_chk)

        self.provider_combo = QComboBox()
        self.provider_combo.setEditable(True)
        for p in MODEL_PRESETS:
            self.provider_combo.addItem(p["label"], p["id"])
        idx = self.provider_combo.findData(self.cfg.provider)
        if idx >= 0:
            self.provider_combo.setCurrentIndex(idx)
        else:
            self.provider_combo.setCurrentText(self.cfg.provider)
        form.addRow("Primary model:", self.provider_combo)

        self.fallback_combo = QComboBox()
        self.fallback_combo.setEditable(True)
        self.fallback_combo.addItem("None", "")
        for p in MODEL_PRESETS:
            if p["free"] and p["vendor"] != "fake":
                self.fallback_combo.addItem(p["label"], p["id"])
        fidx = self.fallback_combo.findData(self.cfg.fallback_provider)
        if fidx >= 0:
            self.fallback_combo.setCurrentIndex(fidx)
        else:
            self.fallback_combo.setCurrentText(self.cfg.fallback_provider)
        form.addRow("Backup model (429):", self.fallback_combo)

        self.autofb_chk = QCheckBox("Auto-switch to backup model on HTTP 429 rate limit")
        self.autofb_chk.setChecked(self.cfg.auto_fallback_on_429)
        form.addRow("", self.autofb_chk)

        self.decider_combo = QComboBox()
        self.decider_combo.addItem("Local heuristics (FREE · offline · recommended)", "local")
        self.decider_combo.addItem("Structured Gemini Flash-Lite (uses free quota)", "structured:gemini:gemini-3.5-flash-lite")
        self.decider_combo.addItem("OpenAI GPT-6 Luna (PAID)", "openai:gpt-6-luna")
        didx = self.decider_combo.findData(self.cfg.decider)
        if didx >= 0:
            self.decider_combo.setCurrentIndex(didx)
        form.addRow("Safety decider:", self.decider_combo)

        self.max_width_spin = QSpinBox()
        self.max_width_spin.setRange(640, 1920)
        self.max_width_spin.setSingleStep(160)
        self.max_width_spin.setValue(self.cfg.frame_max_width)
        self.max_width_spin.setSuffix(" px (lower = faster & fewer tokens)")
        form.addRow("Frame width:", self.max_width_spin)

        self.fps_spin = QDoubleSpinBox()
        self.fps_spin.setRange(0.5, 4.0)
        self.fps_spin.setSingleStep(0.5)
        self.fps_spin.setValue(self.cfg.frame_fps)
        self.fps_spin.setSuffix(" fps")
        form.addRow("Capture rate:", self.fps_spin)

        self.scope_combo = QComboBox()
        self.scope_combo.addItem("Primary Screen", "screen")
        self.scope_combo.addItem("Active Window ROI (sharper text · fewer tokens)", "window_roi")
        self.scope_combo.addItem("All Monitors (Virtual Desktop)", "virtual")
        self.scope_combo.addItem("Private App Target (selected in Popover)", "app")
        scidx = self.scope_combo.findData(self.cfg.capture_scope)
        if scidx >= 0:
            self.scope_combo.setCurrentIndex(scidx)
        form.addRow("Capture scope:", self.scope_combo)

        self.auto_roi_chk = QCheckBox("Auto-crop to active window when it covers <75% of monitor")
        self.auto_roi_chk.setChecked(self.cfg.auto_window_roi)
        form.addRow("", self.auto_roi_chk)

        self.fast_mode_chk = QCheckBox("Fast Mode (warm C# UIA + local aim() snap + compact JSON — ~4–6× faster)")
        self.fast_mode_chk.setChecked(self.cfg.fast_mode)
        form.addRow("", self.fast_mode_chk)

        self.custom_llm_edit = QLineEdit(self.cfg.custom_llm_base_url)
        self.custom_llm_edit.setPlaceholderText("e.g. http://127.0.0.1:1234/v1  (for lmstudio: or custom: models)")
        form.addRow("Custom LLM Base URL:", self.custom_llm_edit)

        self.theme_combo = QComboBox()
        self.theme_combo.addItem("Dark", "dark")
        self.theme_combo.addItem("Light", "light")
        self.theme_combo.setCurrentIndex(0 if self.cfg.theme == "dark" else 1)
        form.addRow("Theme:", self.theme_combo)

        layout.addLayout(form)
        layout.addStretch()
        return w

    # ---------------- Tab 1: Multi-Key Pools (Gemini, OpenRouter, NVIDIA Nemotron) ----------------
    def _build_keys_tab(self) -> QWidget:
        from PySide6.QtWidgets import QScrollArea

        _ensure_migrated()
        outer = QWidget()
        ol = QVBoxLayout(outer)
        ol.setContentsMargins(10, 10, 10, 10)
        ol.setSpacing(8)

        top = QHBoxLayout()
        info = QLabel("Encrypted multi-key pools (Windows Credential Manager). Never written to plaintext.")
        info.setStyleSheet("color: #969CB0; font-size: 11.5px;")
        top.addWidget(info, 1)
        top.addWidget(QLabel("Rotation:"))
        self.rotation_combo = QComboBox()
        self.rotation_combo.addItem("Failover (switch on 429)", "failover")
        self.rotation_combo.addItem("Round-Robin (load balance)", "round-robin")
        self.rotation_combo.setCurrentIndex(1 if self.cfg.key_rotation_mode == "round-robin" else 0)
        top.addWidget(self.rotation_combo)
        ol.addLayout(top)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        inner = QWidget()
        layout = QVBoxLayout(inner)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(10)

        self._pool_containers: dict[str, QVBoxLayout] = {}
        self._pool_label_inputs: dict[str, QLineEdit] = {}
        self._pool_key_inputs: dict[str, QLineEdit] = {}

        pool_specs = [
            ("gemini", "Google Gemini Pool (aistudio.google.com/apikey)"),
            ("openrouter", "OpenRouter Pool (openrouter.ai/keys)"),
            ("nvidia", "NVIDIA Nemotron / NIM Pool (build.nvidia.com)"),
        ]
        for vendor, title_text in pool_specs:
            card = QFrame()
            card.setObjectName("SubCard")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(12, 10, 12, 10)
            cl.setSpacing(6)

            hdr = QLabel(title_text)
            hdr.setStyleSheet("font-weight: 700; font-size: 12.5px; color: #F3F4F8;")
            cl.addWidget(hdr)

            list_box = QVBoxLayout()
            list_box.setSpacing(4)
            cl.addLayout(list_box)
            self._pool_containers[vendor] = list_box
            self._refresh_pool_list(vendor)

            add_row = QHBoxLayout()
            lbl_inp = QLineEdit()
            lbl_inp.setPlaceholderText("Label (e.g. Personal, Work)")
            lbl_inp.setFixedWidth(155)
            add_row.addWidget(lbl_inp)
            key_inp = QLineEdit()
            key_inp.setEchoMode(QLineEdit.EchoMode.Password)
            key_inp.setPlaceholderText("Paste API key to add to pool...")
            add_row.addWidget(key_inp, 1)
            abtn = QPushButton("Add Key")
            abtn.setObjectName("PrimaryBtn")
            abtn.clicked.connect(lambda _c=False, v=vendor: self._add_pool_key(v))
            add_row.addWidget(abtn)
            cl.addLayout(add_row)

            self._pool_label_inputs[vendor] = lbl_inp
            self._pool_key_inputs[vendor] = key_inp
            layout.addWidget(card)

        layout.addStretch()
        scroll.setWidget(inner)
        ol.addWidget(scroll, 1)
        return outer

    def _refresh_pool_list(self, vendor: str) -> None:
        box = self._pool_containers[vendor]
        while box.count():
            item = box.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        entries = key_pool.list_entries(vendor)
        if not entries:
            empty = QLabel("No keys saved yet.")
            empty.setStyleSheet("color: #6B7085; font-size: 11px;")
            box.addWidget(empty)
            return
        for ent in entries:
            row_w = QWidget()
            rl = QHBoxLayout(row_w)
            rl.setContentsMargins(0, 2, 0, 2)
            rl.setSpacing(8)
            status_col = "#34C77B" if ent["cooldown_s"] == 0 and ent["last_status"] == "OK" else "#F5A623"
            if ent["last_status"] == "Invalid":
                status_col = "#F0475E"
            badge = "● " if ent["active"] else "  "
            txt = QLabel(f"{badge}{ent['label']}   {ent['masked']}   ·   {ent['used_today']} today   ·   {ent['last_status']}")
            txt.setStyleSheet(f"color: {status_col}; font-size: 11.5px;")
            rl.addWidget(txt, 1)
            rm = QPushButton("Remove")
            rm.setFixedHeight(24)
            rm.clicked.connect(lambda _c=False, v=vendor, kid=ent["id"]: self._remove_pool_key(v, kid))
            rl.addWidget(rm)
            box.addWidget(row_w)

    def _add_pool_key(self, vendor: str) -> None:
        sec = self._pool_key_inputs[vendor].text().strip()
        lbl = self._pool_label_inputs[vendor].text().strip()
        if not sec:
            return
        key_pool.add_key(vendor, sec, label=lbl)
        self._pool_key_inputs[vendor].clear()
        self._pool_label_inputs[vendor].clear()
        self._refresh_pool_list(vendor)

    def _remove_pool_key(self, vendor: str, key_id: str) -> None:
        key_pool.remove_key(vendor, key_id)
        self._refresh_pool_list(vendor)

    # ---------------- Tab 2: Voice & Hotkeys ----------------
    def _build_voice_tab(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        form.setContentsMargins(16, 16, 16, 16)
        form.setSpacing(12)

        self.always_chk = QCheckBox("Always Listening mode (hands-free continuous mic, no hotkey needed)")
        self.always_chk.setChecked(self.cfg.always_listening)
        form.addRow("", self.always_chk)

        self.wake_edit = QLineEdit(self.cfg.wake_word)
        self.wake_edit.setPlaceholderText("Optional (e.g. 'zero' or 'hey zero'). Blank = act on every spoken command")
        form.addRow("Wake word:", self.wake_edit)

        self.stt_combo = QComboBox()
        self.stt_combo.addItem("Windows Built-In Speech (100% FREE · Offline)", "windows-local")
        self.stt_combo.addItem("Custom Local Whisper / ASR (/v1/audio/transcriptions)", "whisper-local")
        self.stt_combo.addItem("Gemini 3.5 Flash-Lite Audio (FREE Tier · Higher Accuracy)", "gemini")
        self.stt_combo.addItem("Off (text only)", "off")
        sidx = self.stt_combo.findData(self.cfg.stt_backend)
        if sidx >= 0:
            self.stt_combo.setCurrentIndex(sidx)
        form.addRow("Speech-to-text:", self.stt_combo)

        self.asr_url_edit = QLineEdit(self.cfg.custom_asr_url)
        self.asr_url_edit.setPlaceholderText("http://127.0.0.1:8178/v1  (whisper.cpp / faster-whisper / custom ASR)")
        form.addRow("Custom ASR URL:", self.asr_url_edit)

        self.vad_spin = QDoubleSpinBox()
        self.vad_spin.setRange(0.20, 1.50)
        self.vad_spin.setSingleStep(0.05)
        self.vad_spin.setValue(float(self.cfg.vad_silence_s))
        self.vad_spin.setSuffix(" s (lower = faster reply)")
        form.addRow("Voice pause cutoff:", self.vad_spin)

        self.hinglish_chk = QCheckBox("Hinglish & Indian English mode (understands 'Edge kholo', 'volume kam karo', etc.)")
        self.hinglish_chk.setChecked(self.cfg.hinglish_mode)
        form.addRow("", self.hinglish_chk)

        self.lang_combo = QComboBox()
        self.lang_combo.setEditable(True)
        for label, code in [
            ("Indian English / Hinglish (en-IN)", "en-IN"),
            ("Hinglish Explicit (hinglish)", "hinglish"),
            ("US English (en-US)", "en-US"),
            ("Hindi (hi-IN)", "hi-IN"),
        ]:
            self.lang_combo.addItem(label, code)
        lidx = self.lang_combo.findData(self.cfg.stt_language)
        if lidx >= 0:
            self.lang_combo.setCurrentIndex(lidx)
        else:
            self.lang_combo.setCurrentText(self.cfg.stt_language)
        form.addRow("Voice language:", self.lang_combo)

        self.speak_chk = QCheckBox("Speak replies out loud (FREE voice)")
        self.speak_chk.setChecked(self.cfg.speak_replies)
        form.addRow("", self.speak_chk)

        self.neural_chk = QCheckBox("Use natural Edge Neural TTS (falls back to offline Windows SAPI)")
        self.neural_chk.setChecked(self.cfg.use_neural_tts)
        form.addRow("", self.neural_chk)

        self.voice_combo = QComboBox()
        for label, vid in [
            ("Aria (US Female · Natural)", "en-US-AriaNeural"),
            ("Andrew (US Male · Natural)", "en-US-AndrewMultilingualNeural"),
            ("Neerja (India English · Female)", "en-IN-NeerjaNeural"),
            ("Prabhat (India English · Male)", "en-IN-PrabhatNeural"),
            ("Libby (UK Female)", "en-GB-LibbyNeural"),
        ]:
            self.voice_combo.addItem(label, vid)
        vidx = self.voice_combo.findData(self.cfg.neural_voice)
        if vidx >= 0:
            self.voice_combo.setCurrentIndex(vidx)
        form.addRow("Neural voice:", self.voice_combo)

        self.dock_chk = QCheckBox("Show Floating Mini-Dock (draggable screen-edge pill)")
        self.dock_chk.setChecked(self.cfg.show_mini_dock)
        form.addRow("", self.dock_chk)

        self.caption_chk = QCheckBox("Show Live Caption Bubble with Cancel button")
        self.caption_chk.setChecked(self.cfg.show_captions)
        form.addRow("", self.caption_chk)

        self.remote_chk = QCheckBox("Enable Phone Remote Control (local Wi-Fi, token-protected)")
        self.remote_chk.setChecked(self.cfg.remote_enabled)
        form.addRow("", self.remote_chk)

        rem_row = QHBoxLayout()
        rem_lbl = QLabel(self._remote_url if self._remote_url else "Save & Apply with remote enabled to generate LAN URL")
        rem_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        rem_lbl.setStyleSheet("color: #749EFF; font-size: 11px;")
        rem_row.addWidget(rem_lbl, 1)
        if self._remote_url:
            copy_url_btn = QPushButton("Copy URL")
            copy_url_btn.setFixedWidth(84)

            def _copy_remote_url():
                from PySide6.QtWidgets import QApplication

                QApplication.clipboard().setText(self._remote_url)
                copy_url_btn.setText("Copied!")

            copy_url_btn.clicked.connect(_copy_remote_url)
            rem_row.addWidget(copy_url_btn)
        form.addRow("Phone URL:", rem_row)

        self.tts_rate = QSpinBox()
        self.tts_rate.setRange(-6, 6)
        self.tts_rate.setValue(self.cfg.tts_rate)
        form.addRow("Voice speed:", self.tts_rate)

        self.talk_hk = QLineEdit(self.cfg.talk_hotkey)
        form.addRow("Hold-to-talk hotkey:", self.talk_hk)

        self.tog_hk = QLineEdit(self.cfg.toggle_popover_hotkey)
        form.addRow("Show/hide popover:", self.tog_hk)

        self.autostart_chk = QCheckBox("Start Zero automatically when I sign into Windows")
        self.autostart_chk.setChecked(self.cfg.auto_start_windows)
        form.addRow("", self.autostart_chk)

        return w

    # ---------------- Tab 3: Safety & Privacy ----------------
    def _build_safety_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        self.autonomous_chk = QCheckBox("Autonomous Mode (ordinary actions instantly; sensitive actions still ask)")
        self.autonomous_chk.setChecked(self.cfg.autonomous_mode)
        layout.addWidget(self.autonomous_chk)

        self.allow_drive_chk = QCheckBox("Allow Drive mode (lets Zero move your real mouse & keyboard)")
        self.allow_drive_chk.setChecked(self.cfg.allow_drive_mode)
        layout.addWidget(self.allow_drive_chk)

        self.confirm_chk = QCheckBox("Ask before sending, deleting, paying, closing windows, or entering passwords")
        self.confirm_chk.setChecked(self.cfg.confirmations)
        layout.addWidget(self.confirm_chk)

        self.pw_blackout_chk = QCheckBox("Black out password managers (1Password, Bitwarden, KeePassXC, Credential Manager)")
        self.pw_blackout_chk.setChecked(self.cfg.blackout_password_managers)
        layout.addWidget(self.pw_blackout_chk)

        self.ghost_chk = QCheckBox("Show animated Ghost Click preview in Dry-run mode")
        self.ghost_chk.setChecked(self.cfg.dry_run_ghost_preview)
        layout.addWidget(self.ghost_chk)

        self.companion_chk = QCheckBox("Show floating on-screen companion cursor & state badge")
        self.companion_chk.setChecked(self.cfg.show_companion)
        layout.addWidget(self.companion_chk)

        self.assistive_chk = QCheckBox("Assistive pointer tolerance (ignores slight gamepad/drift movements)")
        self.assistive_chk.setChecked(self.cfg.pointer_tolerance == "assistive")
        layout.addWidget(self.assistive_chk)

        self.native_cap_chk = QCheckBox("1:1 native screen capture (sharpest pointer precision, slightly more tokens)")
        self.native_cap_chk.setChecked(self.cfg.native_frame_capture)
        layout.addWidget(self.native_cap_chk)

        cal_row = QHBoxLayout()
        cal_row.addWidget(QLabel("Pointer calibration offset (px):"))
        self.cal_x_spin = QSpinBox()
        self.cal_x_spin.setRange(-80, 80)
        self.cal_x_spin.setPrefix("X: ")
        self.cal_x_spin.setValue(int(self.cfg.pointer_offset_x))
        cal_row.addWidget(self.cal_x_spin)
        self.cal_y_spin = QSpinBox()
        self.cal_y_spin.setRange(-80, 80)
        self.cal_y_spin.setPrefix("Y: ")
        self.cal_y_spin.setValue(int(self.cfg.pointer_offset_y))
        cal_row.addWidget(self.cal_y_spin)
        test_cal_btn = QPushButton("Test Crosshair")
        if self._on_test_calibration:
            test_cal_btn.clicked.connect(lambda: self._on_test_calibration(self.cal_x_spin.value(), self.cal_y_spin.value()))
        cal_row.addWidget(test_cal_btn)
        cal_row.addStretch()
        layout.addLayout(cal_row)

        self.app_notes_chk = QCheckBox("Include per-app notes in planner prompt when targeting that app")
        self.app_notes_chk.setChecked(self.cfg.app_notes_enabled)
        layout.addWidget(self.app_notes_chk)

        # ---- Browser DOM & Visual Intelligence ----
        intel_row = QHBoxLayout()
        self.cdp_chk = QCheckBox("Browser DOM Bridge (CDP loopback port):")
        self.cdp_chk.setChecked(self.cfg.cdp_enabled)
        intel_row.addWidget(self.cdp_chk)
        self.cdp_port_spin = QSpinBox()
        self.cdp_port_spin.setRange(1024, 65535)
        self.cdp_port_spin.setValue(int(self.cfg.cdp_port))
        intel_row.addWidget(self.cdp_port_spin)
        copy_cdp_btn = QPushButton("Copy Browser Flag")

        def _copy_cdp_flag():
            from PySide6.QtWidgets import QApplication
            from .browser_dom import cdp_launch_tip

            QApplication.clipboard().setText(cdp_launch_tip("msedge.exe", self.cdp_port_spin.value()))
            copy_cdp_btn.setText("Copied!")

        copy_cdp_btn.clicked.connect(_copy_cdp_flag)
        intel_row.addWidget(copy_cdp_btn)
        intel_row.addStretch()
        layout.addLayout(intel_row)

        self.icon_match_chk = QCheckBox("Pure-Pillow icon/template matching for unlabeled toolbar buttons")
        self.icon_match_chk.setChecked(self.cfg.enable_icon_matching)
        layout.addWidget(self.icon_match_chk)

        self.redact_pii_chk = QCheckBox("Mask visible emails & phone numbers in OCR before cloud upload (recommended)")
        self.redact_pii_chk.setChecked(self.cfg.redact_pii_in_ocr)
        layout.addWidget(self.redact_pii_chk)

        self.local_only_chk = QCheckBox("Local-only mode (hard block: no cloud providers for screenshot/audio/text)")
        self.local_only_chk.setChecked(getattr(self.cfg, "local_only_mode", False))
        layout.addWidget(self.local_only_chk)

        self.data_flow_chk = QCheckBox("Data-flow log (record which provider received screenshot/audio/text)")
        self.data_flow_chk.setChecked(getattr(self.cfg, "data_flow_logging", True))
        layout.addWidget(self.data_flow_chk)

        self.update_chk = QCheckBox("Check for updates on GitHub Releases (opt-in, never auto-installs)")
        self.update_chk.setChecked(getattr(self.cfg, "update_check_opt_in", False))
        layout.addWidget(self.update_chk)

        self.crash_chk = QCheckBox("Allow redacted crash diagnostics bundles (opt-in)")
        self.crash_chk.setChecked(getattr(self.cfg, "crash_diagnostics_opt_in", False))
        layout.addWidget(self.crash_chk)

        blk_lbl = QLabel("Hands-off blocked apps / window titles (comma-separated — blacked out & never clicked):")
        blk_lbl.setStyleSheet("font-size: 11.5px; color: #98A1B3;")
        layout.addWidget(blk_lbl)
        self.blocked_apps_edit = QLineEdit(", ".join(self.cfg.blocked_apps))
        self.blocked_apps_edit.setPlaceholderText("e.g. chase, bank, payroll, keepass, admin portal")
        layout.addWidget(self.blocked_apps_edit)

        # ---- Live guide/control bundle ----
        live_lbl = QLabel("Live guide & control (barge-in · guide · dry-run · touch-pause · live feed)")
        live_lbl.setStyleSheet("font-weight: 700; font-size: 12px;")
        layout.addWidget(live_lbl)

        self.barge_in_chk = QCheckBox("Barge-in: interrupt / redirect / queue a running task by voice or text")
        self.barge_in_chk.setChecked(getattr(self.cfg, "barge_in_enabled", True))
        layout.addWidget(self.barge_in_chk)

        self.touch_pause_chk = QCheckBox("Touch-to-pause: grabbing mouse/keyboard pauses Zero instantly")
        self.touch_pause_chk.setChecked(getattr(self.cfg, "touch_pause_enabled", True))
        layout.addWidget(self.touch_pause_chk)

        self.guide_chk = QCheckBox("Guide mode: point & annotate without clicking (\"where is X?\", say \"next\")")
        self.guide_chk.setChecked(getattr(self.cfg, "guide_mode_enabled", True))
        layout.addWidget(self.guide_chk)

        self.standing_chk = QCheckBox("Standing rules: learn \"always allow this in this app\" from approvals (never pay/delete/send/run/upload)")
        self.standing_chk.setChecked(getattr(self.cfg, "standing_rules_enabled", True))
        layout.addWidget(self.standing_chk)

        self.learn_optin_chk = QCheckBox("Allow learning sensitive (non-critical) effects when I tick \"always allow\"")
        self.learn_optin_chk.setChecked(getattr(self.cfg, "learn_from_approval_opt_in", False))
        layout.addWidget(self.learn_optin_chk)

        self.live_feed_chk = QCheckBox("Live desktop feed (Skydive-style, OFF by default — screen keyframes go to your configured provider)")
        self.live_feed_chk.setChecked(getattr(self.cfg, "live_feed_enabled", False))
        layout.addWidget(self.live_feed_chk)

        live_row = QHBoxLayout()
        live_row.addWidget(QLabel("Live mode:"))
        self.live_mode_combo = QComboBox()
        self.live_mode_combo.addItem("Keyframe (changed frames only — works with any vision model)", "keyframe")
        self.live_mode_combo.addItem("Realtime stream (Gemini Live websocket; falls back to keyframe)", "realtime")
        _lm = self.live_mode_combo.findData(getattr(self.cfg, "live_feed_mode", "keyframe"))
        self.live_mode_combo.setCurrentIndex(max(0, _lm))
        live_row.addWidget(self.live_mode_combo, 1)
        layout.addLayout(live_row)

        live_caps = QHBoxLayout()
        live_caps.addWidget(QLabel("Max fps:"))
        self.live_fps_spin = QDoubleSpinBox()
        self.live_fps_spin.setRange(0.2, 10.0)
        self.live_fps_spin.setSingleStep(0.5)
        self.live_fps_spin.setValue(float(getattr(self.cfg, "live_feed_fps_cap", 2.0)))
        live_caps.addWidget(self.live_fps_spin)
        live_caps.addWidget(QLabel("Auto-stop (min):"))
        self.live_mins_spin = QSpinBox()
        self.live_mins_spin.setRange(1, 240)
        self.live_mins_spin.setValue(int(getattr(self.cfg, "live_feed_max_minutes", 30)))
        live_caps.addWidget(self.live_mins_spin)
        live_caps.addWidget(QLabel("Frame budget:"))
        self.live_budget_spin = QSpinBox()
        self.live_budget_spin.setRange(10, 100000)
        self.live_budget_spin.setValue(int(getattr(self.cfg, "live_feed_frame_budget", 600)))
        live_caps.addWidget(self.live_budget_spin)
        live_caps.addStretch()
        layout.addLayout(live_caps)

        live_note = QLabel(
            "Live feed honesty: screenshot APIs cannot ingest true video tokens like Skydive. "
            "Keyframe mode sends only changed frames/regions; realtime mode uses Gemini Live's "
            "websocket when available. Local-only mode blocks cloud live feed; blocked apps pause it; "
            "a red LIVE badge stays on screen while it runs."
        )
        live_note.setWordWrap(True)
        live_note.setStyleSheet("color: #98A1B3; font-size: 11.5px;")
        layout.addWidget(live_note)

        # Standing rules + per-app permissions (inspect / revoke)
        rules_lbl = QLabel("Learned standing rules & per-app permissions (select + Revoke to remove)")
        rules_lbl.setStyleSheet("font-weight: 700; font-size: 12px;")
        layout.addWidget(rules_lbl)
        self.rules_list = QListWidget()
        self.rules_list.setFixedHeight(84)
        layout.addWidget(self.rules_list)
        rules_row = QHBoxLayout()
        revoke_btn = QPushButton("Revoke selected")
        revoke_btn.clicked.connect(self._revoke_selected_rule)
        rules_row.addWidget(revoke_btn)
        refresh_rules_btn = QPushButton("Refresh")
        refresh_rules_btn.clicked.connect(self._refresh_rules_list)
        rules_row.addWidget(refresh_rules_btn)
        rules_row.addStretch()
        layout.addLayout(rules_row)
        self._refresh_rules_list()

        warn = QFrame()
        warn.setObjectName("SubCard")
        wl = QVBoxLayout(warn)
        wl.setContentsMargins(12, 10, 12, 10)
        wtxt = QLabel(
            "Safety guarantees:\n"
            "• Esc twice within 1 second immediately stops Zero and releases held keys.\n"
            "• Moving the mouse or pressing a key in Drive mode pauses the agent immediately.\n"
            "• Note: Windows blocks non-admin hooks while an Administrator window has focus."
        )
        wtxt.setWordWrap(True)
        wtxt.setStyleSheet("color: #98A1B3; font-size: 11.5px;")
        wl.addWidget(wtxt)
        layout.addWidget(warn)
        layout.addStretch()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(w)
        return scroll

    # ---- standing rules / per-app permissions helpers ----
    def _refresh_rules_list(self) -> None:
        if not hasattr(self, "rules_list"):
            return
        self.rules_list.clear()
        try:
            from .control import AppPermissionStore, StandingRulesStore

            for rule in StandingRulesStore(CONFIG_DIR / "standing_rules.json").list_rules():
                effect = getattr(rule, "effect", None) or (rule.get("effect") if isinstance(rule, dict) else "")
                app = getattr(rule, "app", None) or (rule.get("app") if isinstance(rule, dict) else "")
                uses = getattr(rule, "uses", None) or (rule.get("uses", 0) if isinstance(rule, dict) else 0)
                item = QListWidgetItem(f"✓ always allow '{effect}' in {app or 'any app'} (used {uses}×)")
                item.setData(Qt.ItemDataRole.UserRole, ("rule", str(effect), str(app)))
                self.rules_list.addItem(item)
            perms = AppPermissionStore(CONFIG_DIR / "app_permissions.json")
            entries = (
                [{"app": a, **(v if isinstance(v, dict) else {"decision": v})}
                 for a, v in perms.list_apps().items()]
                if hasattr(perms, "list_apps") else []
            )
            for entry in entries or []:
                if isinstance(entry, dict):
                    app, decision = str(entry.get("app", "")), str(entry.get("decision", ""))
                else:
                    app = str(getattr(entry, "app", ""))
                    decision = str(getattr(entry, "decision", getattr(entry, "value", "")))
                if not app:
                    continue
                item = QListWidgetItem(f"🖥 {app}: {decision}")
                item.setData(Qt.ItemDataRole.UserRole, ("perm", app, decision))
                self.rules_list.addItem(item)
        except Exception:
            pass
        if self.rules_list.count() == 0:
            self.rules_list.addItem("No learned rules or per-app permissions yet.")

    def _revoke_selected_rule(self) -> None:
        item = self.rules_list.currentItem() if hasattr(self, "rules_list") else None
        if item is None:
            return
        data = item.data(Qt.ItemDataRole.UserRole)
        if not data:
            return
        try:
            from .control import AppPermissionStore, StandingRulesStore
            from .policy import AuditLog

            kind, a, b = data
            if kind == "rule":
                StandingRulesStore(CONFIG_DIR / "standing_rules.json").revoke(a, b)
            else:
                store = AppPermissionStore(CONFIG_DIR / "app_permissions.json")
                if hasattr(store, "clear"):
                    store.clear(a)
                elif hasattr(store, "revoke"):
                    store.revoke(a)
            AuditLog(CONFIG_DIR / "audit.jsonl").record(
                {"event": "standing_rule_revoke", "kind": kind, "a": a, "b": b})
        except Exception:
            pass
        self._refresh_rules_list()

    # ---------------- Tab 4: Macros & Per-App Notes ----------------
    def _build_macros_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        mlbl = QLabel("Quick Action Macros (shown as one-click pills in the popover — format: Name | Mode | Command)")
        mlbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        layout.addWidget(mlbl)
        self.macros_edit = QPlainTextEdit()
        self.macros_edit.setFixedHeight(120)
        lines = [f"{m.get('name','')} | {m.get('mode','dry-run')} | {m.get('text','')}" for m in self.cfg.macros]
        self.macros_edit.setPlainText("\n".join(lines))
        layout.addWidget(self.macros_edit)

        nlbl = QLabel("Per-App Notes (format: AppName: instruction — sent only while targeting that app)")
        nlbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        layout.addWidget(nlbl)
        self.notes_edit = QPlainTextEdit()
        notes = load_app_notes()
        nlines = []
        for app, items in notes.items():
            for it in items:
                nlines.append(f"{app}: {it}")
        self.notes_edit.setPlainText("\n".join(nlines))
        layout.addWidget(self.notes_edit, 1)
        return w

    # ---------------- Tab 5: Teach Mode ----------------
    def _get_skill_store(self) -> SkillStore:
        if self._skill_store is None:
            directory = self._skill_store_dir or (CONFIG_DIR / "skills")
            self._skill_store = SkillStore(directory)
        return self._skill_store

    def _build_teach_tab(self) -> QWidget:
        w = _TeachTabWidget(on_drop_files=lambda paths: self.import_skill_files(paths))
        layout = QVBoxLayout(w)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        intro = QLabel(
            "🎓 Teach Mode — teach Zero a task once, then run it again anytime. "
            "Give it a name and write one command per line (English or Hinglish), "
            "for example:\n"
            "    open chrome\n"
            "    click search box\n"
            "    type weather today\n"
            "    press enter\n"
            "Zero understands each line as a step (which app, which button/field, "
            "what to do) — check the preview below before saving."
        )
        intro.setWordWrap(True)
        intro.setStyleSheet("color: #98A1B3; font-size: 12px;")
        layout.addWidget(intro)

        body = QHBoxLayout()
        body.setSpacing(12)

        # Left: saved skills
        left = QVBoxLayout()
        left.setSpacing(8)
        self.teach_count_lbl = QLabel("Your taught skills (0 total)")
        self.teach_count_lbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        left.addWidget(self.teach_count_lbl)
        self.teach_list = QListWidget()
        if getattr(self.cfg, "theme", "dark") == "dark":
            self.teach_list.setStyleSheet(
                "QListWidget { background: #171B26; color: #F2F4F8; "
                "border: 1px solid #2A3040; border-radius: 8px; }"
                "QListWidget::item:selected { background: #2563EB; }"
            )
        self.teach_list.currentItemChanged.connect(self._on_teach_selection)
        left.addWidget(self.teach_list, 1)
        self.teach_empty_lbl = QLabel(
            "No skills taught yet.\nFill in the form on the right and press "
            "“Save Skill”, or Import… a .zero-skill / .zip pack — imported "
            "skills are saved automatically."
        )
        self.teach_empty_lbl.setWordWrap(True)
        self.teach_empty_lbl.setStyleSheet("color: #98A1B3; font-size: 11.5px;")
        left.addWidget(self.teach_empty_lbl)
        left_btns = QHBoxLayout()
        self.teach_run_btn = QPushButton("▶ Run")
        self.teach_run_btn.setObjectName("PrimaryBtn")
        self.teach_run_btn.setToolTip(
            "Run each step through Zero's normal command path "
            "(same safety confirmations as voice commands)"
        )
        self.teach_run_btn.clicked.connect(self.run_selected_skill)
        if self._on_run_skill is None:
            self.teach_run_btn.setEnabled(False)
            self.teach_run_btn.setToolTip("Running is available from the Zero app")
        left_btns.addWidget(self.teach_run_btn)
        preview_btn = QPushButton("Preview Replay")
        preview_btn.setToolTip("Dry-run only — shows what would happen, clicks nothing")
        preview_btn.clicked.connect(self.preview_replay)
        left_btns.addWidget(preview_btn)
        left.addLayout(left_btns)
        left_btns2 = QHBoxLayout()
        export_btn = QPushButton("Export…")
        export_btn.clicked.connect(lambda: self.export_selected_skill())
        left_btns2.addWidget(export_btn)
        import_btn = QPushButton("Import…")
        import_btn.setToolTip(
            "Import one or many .zero-skill files, or a .zip skill pack. "
            "Imported skills are saved automatically — no need to press "
            "Save Skill. You can also drag files onto this tab.")
        import_btn.clicked.connect(lambda: self.import_skill_file())
        left_btns2.addWidget(import_btn)
        delete_btn = QPushButton("Delete")
        delete_btn.clicked.connect(lambda: self.delete_selected_skill())
        left_btns2.addWidget(delete_btn)
        left.addLayout(left_btns2)
        body.addLayout(left, 2)

        # Right: teach / edit form + preview
        right = QVBoxLayout()
        right.setSpacing(8)
        form = QFormLayout()
        form.setSpacing(8)
        self.teach_name_edit = QLineEdit()
        self.teach_name_edit.setPlaceholderText("e.g. Morning news check")
        form.addRow("Skill name:", self.teach_name_edit)
        self.teach_desc_edit = QLineEdit()
        self.teach_desc_edit.setPlaceholderText("What does this skill do? (optional)")
        form.addRow("Description:", self.teach_desc_edit)
        right.addLayout(form)

        cmd_lbl = QLabel("Steps — one command per line (English / Hinglish):")
        cmd_lbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        right.addWidget(cmd_lbl)
        self.teach_commands_edit = QPlainTextEdit()
        self.teach_commands_edit.setPlaceholderText(
            "open chrome\nclick search box\ntype weather today\npress enter"
        )
        self.teach_commands_edit.setFixedHeight(80)
        self.teach_commands_edit.textChanged.connect(self._refresh_teach_preview)
        right.addWidget(self.teach_commands_edit)

        prev_lbl = QLabel("What Zero understood (preview — nothing runs yet):")
        prev_lbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        right.addWidget(prev_lbl)
        self.teach_preview_edit = QPlainTextEdit()
        self.teach_preview_edit.setReadOnly(True)
        self.teach_preview_edit.setFixedHeight(80)
        right.addWidget(self.teach_preview_edit)


        # Mapped skills: tap exact points + keyboard steps between taps.
        map_lbl = QLabel(
            "🎯 Map by tapping — maximize the target window and set zoom to 100% first, name the "
            "spot, tap it exactly, add typing/keys between taps:")
        map_lbl.setWordWrap(True)
        map_lbl.setStyleSheet("font-weight: 600; font-size: 12px;")
        right.addWidget(map_lbl)
        map_row = QHBoxLayout()
        self.mapped_label_edit = QLineEdit()
        self.mapped_label_edit.setPlaceholderText("Spot name, e.g. Send button")
        map_row.addWidget(self.mapped_label_edit, 2)
        self.map_tap_btn = QPushButton("🎯 Tap Point")
        self.map_tap_btn.setToolTip(
            "Overlay captures your next mouse tap anywhere on screen "
            "(Esc cancels). Exact coordinates are saved.")
        self.map_tap_btn.clicked.connect(lambda: self.start_mapping("click_at"))
        map_row.addWidget(self.map_tap_btn)
        scroll_btn = QPushButton("Tap Scroll Spot")
        scroll_btn.clicked.connect(lambda: self.start_mapping("scroll_at"))
        map_row.addWidget(scroll_btn)
        self.map_multi_btn = QPushButton("🎯 Multi-point")
        self.map_multi_btn.setToolTip(
            "Tap many spots in one session — each tap becomes a mapped "
            "step with a numbered marker. Enter, Done, or Esc finishes "
            "and keeps the points. Settings hides while you tap.")
        self.map_multi_btn.clicked.connect(self.start_multipoint)
        map_row.addWidget(self.map_multi_btn)
        right.addLayout(map_row)
        kb_row = QHBoxLayout()
        self.mapped_type_edit = QLineEdit()
        self.mapped_type_edit.setPlaceholderText("Text to type…")
        kb_row.addWidget(self.mapped_type_edit, 2)
        type_btn = QPushButton("Add Type Step")
        type_btn.clicked.connect(self.add_mapped_type_step)
        kb_row.addWidget(type_btn)
        self.mapped_key_edit = QLineEdit()
        self.mapped_key_edit.setPlaceholderText("Key, e.g. enter / ctrl+s")
        kb_row.addWidget(self.mapped_key_edit, 1)
        key_btn = QPushButton("Add Key Step")
        key_btn.clicked.connect(self.add_mapped_key_step)
        kb_row.addWidget(key_btn)
        right.addLayout(kb_row)
        wait_row = QHBoxLayout()
        self.mapped_wait_spin = QDoubleSpinBox()
        self.mapped_wait_spin.setRange(0.1, 60.0)
        self.mapped_wait_spin.setValue(1.0)
        self.mapped_wait_spin.setSuffix(" s")
        wait_row.addWidget(self.mapped_wait_spin)
        wait_btn = QPushButton("Add Wait")
        wait_btn.clicked.connect(self.add_mapped_wait_step)
        wait_row.addWidget(wait_btn)
        wait_row.addStretch()
        for text, delta in (("↑", -1), ("↓", 1)):
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, d=delta: self.move_mapped_step(d))
            wait_row.addWidget(b)
        del_step_btn = QPushButton("Delete Step")
        del_step_btn.clicked.connect(self.delete_mapped_step)
        wait_row.addWidget(del_step_btn)
        right.addLayout(wait_row)
        self.mapped_list = QListWidget()
        self.mapped_list.setFixedHeight(84)
        if getattr(self.cfg, "theme", "dark") == "dark":
            self.mapped_list.setStyleSheet(
                "QListWidget { background: #171B26; color: #F2F4F8; "
                "border: 1px solid #2A3040; border-radius: 8px; }")
        right.addWidget(self.mapped_list)

        right_btns = QHBoxLayout()
        new_btn = QPushButton("New Skill")
        new_btn.clicked.connect(self._clear_teach_form)
        right_btns.addWidget(new_btn)
        right_btns.addStretch()
        save_btn = QPushButton("Save Skill")
        save_btn.setObjectName("PrimaryBtn")
        save_btn.clicked.connect(self.save_teach_skill)
        right_btns.addWidget(save_btn)
        right.addLayout(right_btns)

        self.teach_status_lbl = QLabel("")
        self.teach_status_lbl.setWordWrap(True)
        self.teach_status_lbl.setStyleSheet("color: #34C77B; font-size: 11.5px;")
        right.addWidget(self.teach_status_lbl)
        body.addLayout(right, 3)

        layout.addLayout(body, 1)
        self.refresh_teach_skills()
        self._refresh_teach_preview()
        return w

    # -- Teach Mode helpers (also used by tests) --
    @staticmethod
    def _format_step(index: int, step) -> str:
        if getattr(step, "mapped", None) is not None:
            mp = step.mapped
            verb = "scroll" if step.action == "scroll_at" else "click"
            return (
                f"{index}. 🎯 {verb} “{step.element_text}” @ {mp.x},{mp.y} "
                f"({mp.rel_x:.1%}, {mp.rel_y:.1%} of "
                f"{mp.app or mp.window_title or 'window'}"
                f"{', maximized' if mp.maximized else ', NOT maximized'}"
                f", zoom {mp.zoom_percent}%)")
        bits = [f"{index}. {step.action}"]
        if step.element_text:
            bits.append(f"“{step.element_text}”")
        if step.role:
            bits.append(f"({step.role})")
        if step.app:
            bits.append(f"in {step.app}")
        if step.value:
            bits.append(f"= {step.value!r}")
        return " ".join(bits) + f"   ← {step.intent}"

    def _teach_workflow_from_form(self) -> TeachWorkflow | None:
        name = self.teach_name_edit.text().strip()
        lines = [ln.strip() for ln in
                 self.teach_commands_edit.toPlainText().splitlines() if ln.strip()]
        mapped_steps = list(self._mapped_recorder.steps)
        if not name or (not lines and not mapped_steps):
            return None
        recorder = TeachRecorder(name, description=self.teach_desc_edit.text().strip())
        for line in lines:
            recorder.add_command(line)
        for step in mapped_steps:
            recorder.add_step(step)
        return recorder.build()

    def _refresh_teach_preview(self) -> None:
        lines = [ln.strip() for ln in
                 self.teach_commands_edit.toPlainText().splitlines() if ln.strip()]
        mapped_steps = list(self._mapped_recorder.steps)
        if not lines and not mapped_steps:
            self.teach_preview_edit.setPlainText(
                "Type steps above or map points by tapping — each step appears here."
            )
            return
        recorder = TeachRecorder(self.teach_name_edit.text().strip() or "skill")
        for line in lines:
            recorder.add_command(line)
        all_steps = list(recorder.steps) + mapped_steps
        self.teach_preview_edit.setPlainText("\n".join(
            self._format_step(i, step) for i, step in enumerate(all_steps, 1)
        ))

    @staticmethod
    def _skills_total_phrase(total: int) -> str:
        return f"{total} skill total" if total == 1 else f"{total} skills total"

    def refresh_teach_skills(self, select_name: str | None = None) -> None:
        store = self._get_skill_store()
        self.teach_list.blockSignals(True)
        self.teach_list.clear()
        for meta in store.list_skills():
            name = str(meta.get("name", ""))
            description = ""
            try:
                description = store.load(name).description
            except Exception:
                description = "(could not read this skill file)"
            text = f"{name} — {meta.get('step_count', 0)} steps"
            if description:
                text += f"\n{description}"
            item = QListWidgetItem(text)
            item.setData(Qt.ItemDataRole.UserRole, name)
            self.teach_list.addItem(item)
            if select_name and name == select_name:
                self.teach_list.setCurrentItem(item)
        self.teach_list.blockSignals(False)
        total = self.teach_list.count()
        self.teach_count_lbl.setText(f"Your taught skills ({total} total)")
        self.teach_empty_lbl.setVisible(total == 0)
        if select_name:
            self._on_teach_selection(self.teach_list.currentItem(), None)

    def _selected_skill_name(self) -> str:
        item = self.teach_list.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole)) if item else ""

    def _load_selected_workflow(self) -> TeachWorkflow | None:
        name = self._selected_skill_name()
        if not name:
            self.teach_status_lbl.setText("Select a saved skill first.")
            return None
        try:
            return self._get_skill_store().load(name)
        except Exception as exc:
            self.teach_status_lbl.setText(f"Could not load “{name}”: {exc}")
            return None

    def _on_teach_selection(self, current, _previous) -> None:
        if current is None:
            return
        name = str(current.data(Qt.ItemDataRole.UserRole) or "")
        if not name:
            return
        try:
            workflow = self._get_skill_store().load(name)
        except Exception as exc:
            self.teach_status_lbl.setText(f"Could not load “{name}”: {exc}")
            return
        self.teach_name_edit.setText(workflow.name)
        self.teach_desc_edit.setText(workflow.description)
        self._mapped_recorder.clear()
        self.teach_commands_edit.blockSignals(True)
        if any(step.is_mapped for step in workflow.steps):
            # Preserve exact mapped order in the draft list.
            self._mapped_recorder.steps = list(workflow.steps)
            self.teach_commands_edit.setPlainText("")
        else:
            self.teach_commands_edit.setPlainText("\n".join(workflow.intents))
        self.teach_commands_edit.blockSignals(False)
        self._refresh_mapped_list()
        self._refresh_teach_preview()
        self.teach_status_lbl.setText(
            f"Loaded “{workflow.name}” ({len(workflow.steps)} steps). "
            "Edit and Save to update it, or press Run."
        )

    def _clear_teach_form(self) -> None:
        self.teach_list.setCurrentRow(-1)
        self.teach_name_edit.clear()
        self.teach_desc_edit.clear()
        self.teach_commands_edit.clear()
        self._mapped_recorder.clear()
        if hasattr(self, "mapped_list"):
            self._refresh_mapped_list()
        self.teach_status_lbl.setText("")
        self._refresh_teach_preview()
        self.teach_name_edit.setFocus()


    # -- Mapped skills (tap exact points + keyboard steps) --
    def _refresh_mapped_list(self) -> None:
        if not hasattr(self, "mapped_list"):
            return
        current = self.mapped_list.currentRow()
        self.mapped_list.clear()
        for i, step in enumerate(self._mapped_recorder.steps, 1):
            self.mapped_list.addItem(self._format_step(i, step))
        if 0 <= current < self.mapped_list.count():
            self.mapped_list.setCurrentRow(current)

    def add_mapped_type_step(self) -> bool:
        text = self.mapped_type_edit.text()
        if not text:
            self.teach_status_lbl.setText("Type the text first, then Add Type Step.")
            return False
        self._mapped_recorder.type_text(text)
        self.mapped_type_edit.clear()
        self._refresh_mapped_list()
        self._refresh_teach_preview()
        return True

    def add_mapped_key_step(self) -> bool:
        combo = self.mapped_key_edit.text().strip()
        if not combo:
            self.teach_status_lbl.setText("Enter a key (e.g. enter or ctrl+s) first.")
            return False
        self._mapped_recorder.press(combo)
        self.mapped_key_edit.clear()
        self._refresh_mapped_list()
        self._refresh_teach_preview()
        return True

    def add_mapped_wait_step(self) -> bool:
        self._mapped_recorder.wait(float(self.mapped_wait_spin.value()))
        self._refresh_mapped_list()
        self._refresh_teach_preview()
        return True

    def delete_mapped_step(self) -> bool:
        row = self.mapped_list.currentRow()
        if row < 0 or not self._mapped_recorder.delete(row):
            self.teach_status_lbl.setText("Select a mapped step first.")
            return False
        self._refresh_mapped_list()
        self._refresh_teach_preview()
        return True

    def move_mapped_step(self, delta: int) -> bool:
        row = self.mapped_list.currentRow()
        if row < 0 or not self._mapped_recorder.move(row, delta):
            return False
        self._refresh_mapped_list()
        self.mapped_list.setCurrentRow(row + delta)
        self._refresh_teach_preview()
        return True

    def start_mapping(self, action: str = "click_at") -> None:
        """Single tap: Settings hides, overlay captures, Settings returns."""
        self.teach_status_lbl.setText(
            "🎯 Maximize the target window, set zoom to 100%, then tap the "
            "exact spot (Esc cancels).")

        def _tapped(x, y):
            self._restore_after_tap()
            try:
                self.record_mapped_tap(x, y, action=action)
            except Exception as exc:  # failsafe: dialog is already back
                self.teach_status_lbl.setText(f"Mapping failed: {exc}")

        def _cancelled():
            self._restore_after_tap()
            self.teach_status_lbl.setText("Mapping cancelled.")

        self._tap_overlay = _TapCaptureOverlay(on_tap=_tapped,
                                               on_cancel=_cancelled)
        self._hide_for_tap()
        try:
            self._tap_overlay.show()
            self._tap_overlay.raise_()
            self._tap_overlay.activateWindow()
            self._tap_overlay.setFocus()
        except Exception:
            self._restore_after_tap()
            raise

    # -- Multi-point mapping: many taps, one session --
    def start_multipoint(self) -> None:
        base = self.mapped_label_edit.text().strip()
        self._multi_session = {
            "base_label": base,
            "count": 0,
            "markers": [],
            "prompted_windows": set(),
        }
        self.teach_status_lbl.setText(
            "🎯 Multi-point: maximize the window, zoom 100%, tap each spot. "
            "Enter / Done / Esc finishes and keeps the points.")
        self._show_multipoint_overlay()

    def _show_multipoint_overlay(self) -> None:
        session = self._multi_session or {}
        self._tap_overlay = _TapCaptureOverlay(
            on_tap=self._on_multipoint_tap,
            multi=True,
            on_finish=self._finish_multipoint,
            markers=list(session.get("markers", [])))
        self._hide_for_tap()
        try:
            self._tap_overlay.show()
            self._tap_overlay.raise_()
            self._tap_overlay.activateWindow()
            self._tap_overlay.setFocus()
        except Exception:
            self._restore_after_tap()
            raise

    def _on_multipoint_tap(self, x: int, y: int):
        """Record one multi-point tap; return its marker label or False."""
        session = self._multi_session
        if session is None:
            return False
        from .win_platform import mapped_window_context
        try:
            context = mapped_window_context(int(x), int(y))
        except Exception:
            context = {"rect": (0, 0, 1920, 1080), "maximized": True,
                       "app": "", "title": "", "screen_size": (1920, 1080),
                       "dpi_scale": 1.0, "zoom_percent": 100, "hwnd": 0}
        window_key = (str(context.get("app", "")),
                      str(context.get("title", "")),
                      tuple(context.get("rect") or ()))
        if not context.get("maximized") and \
                window_key not in session["prompted_windows"]:
            session["prompted_windows"].add(window_key)
            # Pause the session: close overlay, show Settings, prompt.
            if self._tap_overlay is not None:
                session["markers"] = list(self._tap_overlay.markers)
                self._tap_overlay.close()
            self._restore_after_tap()
            answer = QMessageBox.question(
                self, "Window not maximized",
                "This window is not fully maximized. Mapped skills replay "
                "most exactly when the window is maximized and zoom is "
                "100%.\n\nYes = maximize it first, then continue tapping "
                "(this tap is not recorded).\nNo = record this point "
                "anyway and keep tapping.\nCancel = finish multi-point, "
                "keeping points tapped so far.",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel)
            if answer == QMessageBox.StandardButton.Cancel:
                self._finish_multipoint(session["markers"])
                return False
            if answer == QMessageBox.StandardButton.Yes:
                hwnd = int(context.get("hwnd") or 0)
                if hwnd:
                    from .win_platform import focus_window, set_window_state
                    set_window_state(hwnd, "maximize")
                    focus_window(hwnd)
                self.teach_status_lbl.setText(
                    "Window maximized — set zoom to 100%, keep tapping.")
                self._show_multipoint_overlay()
                return False
            # No: record this point, then resume the overlay.
            label = self._record_multipoint_step(x, y, context)
            if label:
                session["markers"].append((int(x), int(y), label))
            self._show_multipoint_overlay()
            return False  # marker already added via session markers
        return self._record_multipoint_step(x, y, context)

    def _record_multipoint_step(self, x: int, y: int, context: dict):
        session = self._multi_session
        if session is None:
            return False
        session["count"] += 1
        base = session.get("base_label") or "Spot"
        label = f"{base} {session['count']}"
        ok = self.record_mapped_tap(
            int(x), int(y), action="click_at", context=context,
            confirm_not_maximized=False, label_override=label)
        return label if ok else False

    def _finish_multipoint(self, markers=None) -> None:
        session = self._multi_session
        count = int(session.get("count", 0)) if session else 0
        self._multi_session = None
        self._tap_overlay = None
        self._restore_after_tap()
        self._refresh_mapped_list()
        self._refresh_teach_preview()
        if count:
            self.teach_status_lbl.setText(
                f"🎯 Multi-point done: {count} point(s) mapped and kept. "
                "Rename/reorder/delete steps, add typing/keys, then Save Skill.")
        else:
            self.teach_status_lbl.setText(
                "Multi-point finished — no points tapped.")

    def record_mapped_tap(self, x: int, y: int, action: str = "click_at",
                          context: dict | None = None,
                          confirm_not_maximized: bool = True,
                          label_override: str | None = None) -> bool:
        """Record one tapped point. ``context`` injectable for tests."""
        if context is None:
            from .win_platform import mapped_window_context
            context = mapped_window_context(int(x), int(y))
        if not context.get("maximized") and confirm_not_maximized:
            answer = QMessageBox.question(
                self, "Window not maximized",
                "This window is not fully maximized. Mapped skills replay "
                "most exactly when the window is maximized and zoom is "
                "100%.\n\nYes = maximize it first, then tap again.\n"
                "No = record this point anyway.\nCancel = stop mapping.",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel)
            if answer == QMessageBox.StandardButton.Cancel:
                self.teach_status_lbl.setText("Mapping cancelled.")
                return False
            if answer == QMessageBox.StandardButton.Yes:
                hwnd = int(context.get("hwnd") or 0)
                if hwnd:
                    from .win_platform import focus_window, set_window_state
                    set_window_state(hwnd, "maximize")
                    focus_window(hwnd)
                self.teach_status_lbl.setText(
                    "Window maximized — set zoom to 100%, then tap the spot again.")
                self.start_mapping(action)
                return False
        label = (label_override or self.mapped_label_edit.text().strip()
                 or "mapped point")
        step = self._mapped_recorder.tap(
            int(x), int(y), tuple(context["rect"]), label=label,
            app=str(context.get("app", "")),
            window_title=str(context.get("title", "")),
            screen_size=tuple(context.get("screen_size") or (0, 0)),
            dpi_scale=float(context.get("dpi_scale", 1.0)),
            maximized=bool(context.get("maximized")),
            zoom_percent=int(context.get("zoom_percent", 100) or 100))
        if action == "scroll_at":
            step.action = "scroll_at"
            step.value = "-5"
            step.intent = f"scroll at {label} at {int(x)},{int(y)}"
        self.mapped_label_edit.clear()
        self._refresh_mapped_list()
        self._refresh_teach_preview()
        mp = step.mapped
        self.teach_status_lbl.setText(
            f"🎯 Mapped “{label}” @ {mp.x},{mp.y} "
            f"({mp.rel_x:.1%}, {mp.rel_y:.1%} of "
            f"{mp.app or mp.window_title or 'window'}"
            f"{', maximized' if mp.maximized else ', NOT maximized'}"
            f", zoom {mp.zoom_percent}%). Add typing/keys or tap the next spot.")
        return True

    def save_teach_skill(self) -> bool:
        workflow = self._teach_workflow_from_form()
        if workflow is None:
            self.teach_status_lbl.setText(
                "Give the skill a name and at least one step, then save."
            )
            return False
        try:
            self._get_skill_store().save(workflow)
        except Exception as exc:
            self.teach_status_lbl.setText(f"Could not save skill: {exc}")
            return False
        self.refresh_teach_skills(select_name=workflow.name)
        self.teach_status_lbl.setText(
            f"✅ Saved “{workflow.name}” ({len(workflow.steps)} steps). "
            "It is in your list on the left — press Run anytime."
        )
        return True

    def delete_selected_skill(self, confirm: bool = True) -> bool:
        name = self._selected_skill_name()
        if not name:
            self.teach_status_lbl.setText("Select a saved skill first.")
            return False
        if confirm:
            answer = QMessageBox.question(
                self, "Delete taught skill",
                f"Delete “{name}”? This cannot be undone.",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return False
        deleted = self._get_skill_store().delete(name)
        if deleted:
            self._clear_teach_form()
            self.refresh_teach_skills()
            total = self.teach_list.count()
            self.teach_status_lbl.setText(
                f"Deleted “{name}” — {self._skills_total_phrase(total)}."
            )
        return deleted

    def export_selected_skill(self, path: str | None = None) -> str:
        workflow = self._load_selected_workflow()
        if workflow is None:
            return ""
        if not path:
            path, _ = QFileDialog.getSaveFileName(
                self, "Export taught skill",
                f"{slugify(workflow.name)}.zero-skill",
                "Zero skill (*.zero-skill)",
            )
            if not path:
                return ""
        try:
            export_skill(workflow, path=path)
        except Exception as exc:
            QMessageBox.warning(self, "Export failed", str(exc))
            self.teach_status_lbl.setText(f"Export failed: {exc}")
            return ""
        self.teach_status_lbl.setText(f"Exported “{workflow.name}” to {path}")
        return path

    def import_skill_files(self, paths: list[str] | None = None) -> bool:
        """Batch import: many .zero-skill files and/or .zip packs at once.

        Duplicates are skipped (never silently overwritten) and per-file
        failures are reported in the summary; one bad file never blocks
        the rest of the pack.
        """
        if not paths:
            paths, _ = QFileDialog.getOpenFileNames(
                self, "Import taught skills", "",
                "Zero skills (*.zero-skill *.zip);;"
                "Zero skill (*.zero-skill);;Skill pack (*.zip);;All files (*)",
            )
            if not paths:
                return False
        result = import_skills(self._get_skill_store(), list(paths))
        if result.imported:
            self.refresh_teach_skills(select_name=result.imported[0])
        icon = "✅ " if result.imported else "⚠ "
        status = icon + result.summary()
        if result.imported:
            # import_skills() already persisted each skill to the store;
            # say so explicitly so nobody hunts for a Save button.
            total = self.teach_list.count()
            status += (
                f" Saved automatically — {self._skills_total_phrase(total)}; "
                "they'll be there next launch."
            )
        self.teach_status_lbl.setText(status)
        if result.errors and not result.imported:
            QMessageBox.warning(
                self, "Import failed",
                "No skills could be imported:\n" + result.summary(),
            )
        return bool(result.imported)

    def import_skill_file(self, path: str | None = None) -> bool:
        if not path:
            # No explicit path: multi-select dialog (files and/or zip packs).
            return self.import_skill_files()
        try:
            workflow = import_skill(path)  # verifies SHA-256 integrity
        except (SkillPackageError, OSError, ValueError) as exc:
            QMessageBox.warning(
                self, "Import failed",
                f"This skill file could not be verified or read:\n{exc}",
            )
            self.teach_status_lbl.setText(f"Import failed: {exc}")
            return False
        self._get_skill_store().save(workflow)
        self.refresh_teach_skills(select_name=workflow.name)
        total = self.teach_list.count()
        self.teach_status_lbl.setText(
            f"✅ Imported “{workflow.name}” ({len(workflow.steps)} steps) — "
            "integrity verified and saved automatically "
            f"({self._skills_total_phrase(total)}; "
            "it'll be there next launch)."
        )
        return True

    def preview_replay(self) -> str:
        """Dry-run replay plan. Never clicks or types anything."""
        workflow = self._load_selected_workflow()
        if workflow is None:
            return ""
        plan = plan_replay(workflow, [])
        lines = [
            f"Replay preview for “{workflow.name}” — dry-run only, nothing was clicked.",
            plan.summary(),
            "",
        ]
        for i, resolved in enumerate(plan.steps, 1):
            lines.append(
                f"{self._format_step(i, resolved.step)}  [{resolved.status}]"
            )
            if resolved.point is not None:
                lines.append(
                    f"    ↳ 👻 ghost marker at {resolved.point[0]},"
                    f"{resolved.point[1]} (preview only, nothing clicked)"
                    + ("; will maximize window first"
                       if resolved.needs_maximize else "")
                    + (f"; ⚠ {resolved.warning}" if resolved.warning else ""))
            elif resolved.status != "resolved":
                lines.append(
                    "    ↳ will look for this on screen when you press Run"
                )
        text = "\n".join(lines)
        self.teach_preview_edit.setPlainText(text)
        self.teach_status_lbl.setText(
            "Preview only — press Run to actually do these steps."
        )
        return text

    def run_selected_skill(self) -> bool:
        workflow = self._load_selected_workflow()
        if workflow is None or self._on_run_skill is None:
            return False
        answer = QMessageBox.question(
            self, "Run taught skill",
            f"Run “{workflow.name}” ({len(workflow.steps)} steps) now?\n"
            "Each step goes through Zero's normal safety checks, "
            "exactly like a voice command.",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        if any(step.is_mapped for step in workflow.steps):
            self._on_run_skill(workflow)  # type: ignore[arg-type]
        else:
            self._on_run_skill(list(workflow.intents))
        self.accept()
        return True

    # ---------------- Tab 6: History & Latency Dashboard ----------------
    def _build_history_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)

        hist = load_history(80)
        saved = self.quota.total_instant_saved()
        summary = QLabel(f"Recent actions: {len(hist)}  ·  Free instant commands saved today: {saved}")
        summary.setStyleSheet("font-weight: 600; color: #34C77B;")
        layout.addWidget(summary)

        table = QTableWidget(len(hist), 8)
        table.setHorizontalHeaderLabels(["Time", "Mode", "Action / Task", "Coords", "Source", "Verified", "Latency", "Status"])
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        for row, item in enumerate(hist):
            ts = datetime.datetime.fromtimestamp(float(item.get("ts", 0))).strftime("%H:%M:%S")
            table.setItem(row, 0, QTableWidgetItem(ts))
            table.setItem(row, 1, QTableWidgetItem(str(item.get("mode", ""))))
            table.setItem(row, 2, QTableWidgetItem(str(item.get("text", item.get("line", "")))))
            sx, sy = item.get("sx"), item.get("sy")
            coords_txt = f"({sx}, {sy})" if sx is not None and sy is not None else "—"
            table.setItem(row, 3, QTableWidgetItem(coords_txt))
            table.setItem(row, 4, QTableWidgetItem(str(item.get("source") or "—")))
            ver = item.get("verified")
            table.setItem(row, 5, QTableWidgetItem("✓" if ver is True else ("○" if ver is False else "—")))
            lat = item.get("latency_ms")
            lat_item = QTableWidgetItem(f"{lat:.0f} ms" if isinstance(lat, (int, float)) else "—")
            timings = item.get("timings")
            if isinstance(timings, dict):
                tip = " · ".join(f"{k.replace('_ms', '')}={v:.0f}ms" for k, v in timings.items() if isinstance(v, (int, float)))
                if tip:
                    lat_item.setToolTip(tip)
            table.setItem(row, 6, lat_item)
            table.setItem(row, 7, QTableWidgetItem(str(item.get("status", ""))))
        layout.addWidget(table, 1)

        rerun_row = QHBoxLayout()
        rerun_row.addStretch()
        rerun_btn = QPushButton("Re-run Selected Task")
        rerun_btn.setObjectName("PrimaryBtn")

        def _rerun_selected():
            r = table.currentRow()
            if r < 0:
                return
            cell = table.item(r, 2)
            task_txt = cell.text().strip() if cell else ""
            if task_txt and self._on_rerun_task:
                self._on_rerun_task(task_txt)
                self.accept()

        rerun_btn.clicked.connect(_rerun_selected)
        rerun_row.addWidget(rerun_btn)
        layout.addLayout(rerun_row)
        return w

    # ---------------- Tab 7: Diagnostics & Self-Health (#10) ----------------
    def _build_diagnostics_tab(self) -> QWidget:
        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(10)

        self._diag_table = QTableWidget(0, 3)
        self._diag_table.setHorizontalHeaderLabels(["Check", "Status", "Details"])
        self._diag_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        self._diag_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        layout.addWidget(self._diag_table, 1)

        btn_row = QHBoxLayout()
        if self._routines_list:
            rlbl = QLabel(f"Saved routines ({len(self._routines_list)}): " + ", ".join(self._routines_list[:6]))
            rlbl.setStyleSheet("color: #98A1B3; font-size: 11.5px;")
            btn_row.addWidget(rlbl, 1)
        else:
            btn_row.addStretch()
        refresh_btn = QPushButton("Re-run Checks")
        refresh_btn.clicked.connect(lambda: self._populate_diagnostics(force=True))
        btn_row.addWidget(refresh_btn)
        repair_btn = QPushButton("Restart AI Engine")
        repair_btn.setObjectName("PrimaryBtn")
        if self._on_repair_brain:
            repair_btn.clicked.connect(lambda: (self._on_repair_brain(), self.accept()))
        btn_row.addWidget(repair_btn)
        layout.addLayout(btn_row)
        return w

    def _on_tab_changed(self, index: int) -> None:
        if index == TAB_DIAGNOSTICS and not self._diag_loaded:
            self._populate_diagnostics()

    def _populate_diagnostics(self, force: bool = False) -> None:
        if self._diag_loaded and not force:
            return
        self._diag_loaded = True
        rows = self._diagnostics_fn() if self._diagnostics_fn else []
        self._diag_table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            self._diag_table.setItem(i, 0, QTableWidgetItem(str(r["name"])))
            self._diag_table.setItem(i, 1, QTableWidgetItem("OK" if r["ok"] else "Attention"))
            self._diag_table.setItem(i, 2, QTableWidgetItem(str(r["detail"])))

    # ---------------- Tab 8: About Zero & Creator Fingerprint ----------------
    def _build_about_tab(self) -> QWidget:
        from . import (
            APP_NAME,
            CREATOR_GITHUB,
            CREATOR_GITHUB_URL,
            CREATOR_NAME,
            CREATOR_TAGLINE,
            REPO_URL,
            WEBSITE_URL,
            __version__,
        )
        from .theme import make_app_pixmap

        w = QWidget()
        layout = QVBoxLayout(w)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(14)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        icon_lbl = QLabel()
        icon_lbl.setFixedSize(96, 96)
        icon_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        icon_lbl.setPixmap(make_app_pixmap("idle", 96))
        layout.addWidget(icon_lbl, 0, Qt.AlignmentFlag.AlignCenter)

        title = QLabel(f"{APP_NAME}  v{__version__}")
        title.setStyleSheet("font-size: 22px; font-weight: 800; color: #38BDF8; letter-spacing: 0.5px;")
        layout.addWidget(title, 0, Qt.AlignmentFlag.AlignCenter)

        tag = QLabel(CREATOR_TAGLINE)
        tag.setStyleSheet("font-size: 13px; color: #F3F4F8; font-weight: 600;")
        layout.addWidget(tag, 0, Qt.AlignmentFlag.AlignCenter)

        gh_lbl = QLabel(
            f'<a href="{CREATOR_GITHUB_URL}" style="color:#38BDF8; text-decoration:none; font-weight:600;">GitHub: @{CREATOR_GITHUB}</a>'
            f'  &nbsp;·&nbsp;  <a href="{REPO_URL}" style="color:#818CF8; text-decoration:none;">Repository</a>'
            f'  &nbsp;·&nbsp;  <a href="{WEBSITE_URL}" style="color:#34D399; text-decoration:none;">askzero.vercel.app</a>'
        )
        gh_lbl.setOpenExternalLinks(True)
        gh_lbl.setTextFormat(Qt.TextFormat.RichText)
        gh_lbl.setStyleSheet("font-size: 12.5px;")
        layout.addWidget(gh_lbl, 0, Qt.AlignmentFlag.AlignCenter)

        card = QFrame()
        card.setObjectName("SubCard")
        cl = QVBoxLayout(card)
        cl.setContentsMargins(18, 14, 18, 14)
        cl.setSpacing(6)
        desc = QLabel(
            f"Built & customized by {CREATOR_NAME} (@{CREATOR_GITHUB}) for Windows 11.\n"
            "• Autonomous voice + screen control ($0 free-tier smart guard)\n"
            "• Hinglish & Indian English voice understanding\n"
            "• Precision glowing Skydive-style cursor, Mini-Dock & Guide arrows\n"
            "• Always-listening hands-free voice, routines, workspaces & remote\n"
            "• 100% standalone native multi-provider engine (Gemini · NVIDIA · OpenRouter · Ollama)"
        )
        desc.setWordWrap(True)
        desc.setStyleSheet("color: #969CB0; font-size: 12px;")
        cl.addWidget(desc)
        layout.addWidget(card)
        layout.addStretch()
        return w

    def _save(self) -> None:
        # Provider id from combo data or custom typed text
        prov = self.provider_combo.currentData()
        if not prov or self.provider_combo.currentText() not in [p["label"] for p in MODEL_PRESETS]:
            prov = self.provider_combo.currentText().strip() or self.cfg.provider
        fb = self.fallback_combo.currentData()
        if fb is None:
            fb = self.fallback_combo.currentText().strip()

        new_cfg = AppConfig(**{k: getattr(self.cfg, k) for k in self.cfg.__dataclass_fields__})
        new_cfg.strictly_free_mode = self.strict_free_chk.isChecked()
        new_cfg.key_rotation_mode = str(self.rotation_combo.currentData() or "failover")
        new_cfg.provider = str(prov)
        new_cfg.fallback_provider = str(fb or "")
        new_cfg.auto_fallback_on_429 = self.autofb_chk.isChecked()
        new_cfg.decider = str(self.decider_combo.currentData() or "local")
        new_cfg.frame_max_width = int(self.max_width_spin.value())
        new_cfg.frame_fps = float(self.fps_spin.value())
        new_cfg.capture_scope = str(self.scope_combo.currentData() or "screen")
        new_cfg.auto_window_roi = self.auto_roi_chk.isChecked()
        new_cfg.fast_mode = self.fast_mode_chk.isChecked()
        new_cfg.custom_llm_base_url = self.custom_llm_edit.text().strip()
        new_cfg.theme = str(self.theme_combo.currentData() or "dark")

        new_cfg.always_listening = self.always_chk.isChecked()
        new_cfg.wake_word = self.wake_edit.text().strip().lower()
        new_cfg.stt_backend = str(self.stt_combo.currentData() or "windows-local")
        new_cfg.custom_asr_url = self.asr_url_edit.text().strip() or "http://127.0.0.1:8178/v1"
        new_cfg.vad_silence_s = float(self.vad_spin.value())
        new_cfg.hinglish_mode = self.hinglish_chk.isChecked()
        lang_val = self.lang_combo.currentData()
        preset_labels = {
            "Indian English / Hinglish (en-IN)",
            "Hinglish Explicit (hinglish)",
            "US English (en-US)",
            "Hindi (hi-IN)",
        }
        if not lang_val or self.lang_combo.currentText() not in preset_labels:
            lang_val = self.lang_combo.currentText().strip()
        new_cfg.stt_language = str(lang_val or "en-IN")
        new_cfg.speak_replies = self.speak_chk.isChecked()
        new_cfg.use_neural_tts = self.neural_chk.isChecked()
        new_cfg.neural_voice = str(self.voice_combo.currentData() or "en-US-AriaNeural")
        new_cfg.show_mini_dock = self.dock_chk.isChecked()
        new_cfg.show_captions = self.caption_chk.isChecked()
        new_cfg.remote_enabled = self.remote_chk.isChecked()
        new_cfg.tts_rate = int(self.tts_rate.value())
        new_cfg.talk_hotkey = self.talk_hk.text().strip() or "Ctrl+Space"
        new_cfg.toggle_popover_hotkey = self.tog_hk.text().strip() or "Ctrl+Shift+Space"
        new_cfg.auto_start_windows = self.autostart_chk.isChecked()

        new_cfg.autonomous_mode = self.autonomous_chk.isChecked()
        new_cfg.allow_drive_mode = self.allow_drive_chk.isChecked()
        if not new_cfg.allow_drive_mode and new_cfg.mode == "drive":
            new_cfg.mode = "dry-run"
        new_cfg.confirmations = self.confirm_chk.isChecked()  # independent: sensitive actions confirm even when autonomous
        new_cfg.blackout_password_managers = self.pw_blackout_chk.isChecked()
        new_cfg.dry_run_ghost_preview = self.ghost_chk.isChecked()
        new_cfg.show_companion = self.companion_chk.isChecked()
        new_cfg.pointer_tolerance = "assistive" if self.assistive_chk.isChecked() else "normal"
        new_cfg.native_frame_capture = self.native_cap_chk.isChecked()
        new_cfg.pointer_offset_x = int(self.cal_x_spin.value())
        new_cfg.pointer_offset_y = int(self.cal_y_spin.value())
        new_cfg.app_notes_enabled = self.app_notes_chk.isChecked()
        new_cfg.cdp_enabled = self.cdp_chk.isChecked()
        new_cfg.cdp_port = int(self.cdp_port_spin.value())
        new_cfg.enable_icon_matching = self.icon_match_chk.isChecked()
        new_cfg.redact_pii_in_ocr = self.redact_pii_chk.isChecked()
        new_cfg.local_only_mode = self.local_only_chk.isChecked()
        new_cfg.data_flow_logging = self.data_flow_chk.isChecked()
        new_cfg.update_check_opt_in = self.update_chk.isChecked()
        new_cfg.crash_diagnostics_opt_in = self.crash_chk.isChecked()
        new_cfg.blocked_apps = [p.strip() for p in self.blocked_apps_edit.text().split(",") if p.strip()]
        new_cfg.barge_in_enabled = self.barge_in_chk.isChecked()
        new_cfg.touch_pause_enabled = self.touch_pause_chk.isChecked()
        new_cfg.guide_mode_enabled = self.guide_chk.isChecked()
        new_cfg.standing_rules_enabled = self.standing_chk.isChecked()
        new_cfg.learn_from_approval_opt_in = self.learn_optin_chk.isChecked()
        new_cfg.live_feed_enabled = self.live_feed_chk.isChecked()
        new_cfg.live_feed_mode = str(self.live_mode_combo.currentData() or "keyframe")
        new_cfg.live_feed_fps_cap = float(self.live_fps_spin.value())
        new_cfg.live_feed_max_minutes = int(self.live_mins_spin.value())
        new_cfg.live_feed_frame_budget = int(self.live_budget_spin.value())

        # Parse macros
        macros = []
        for raw in self.macros_edit.toPlainText().splitlines():
            parts = [p.strip() for p in raw.split("|")]
            if len(parts) >= 3 and parts[0] and parts[2]:
                macros.append({"name": parts[0][:22], "mode": parts[1] or "dry-run", "text": parts[2], "icon": "▶"})
        if macros:
            new_cfg.macros = macros[:6]

        # Parse per-app notes
        notes_map: dict[str, list[str]] = {}
        for raw in self.notes_edit.toPlainText().splitlines():
            if ":" in raw:
                app, txt = raw.split(":", 1)
                if app.strip() and txt.strip():
                    notes_map.setdefault(app.strip(), []).append(txt.strip())
        save_app_notes(notes_map)

        ok, err = new_cfg.validate_strict_free()
        if not ok:
            QMessageBox.warning(self, "Strictly Free Mode", err)
            return

        need_restart = (
            new_cfg.provider != self.cfg.provider
            or new_cfg.decider != self.cfg.decider
            or new_cfg.strictly_free_mode != self.cfg.strictly_free_mode
            or new_cfg.stt_backend != self.cfg.stt_backend
            or new_cfg.stt_language != self.cfg.stt_language
            or new_cfg.allow_drive_mode != self.cfg.allow_drive_mode
            or new_cfg.confirmations != self.cfg.confirmations
            or new_cfg.autonomous_mode != self.cfg.autonomous_mode
        )
        new_cfg.onboarding_done = True
        new_cfg.save()
        self.on_save(new_cfg, need_restart)
        self.accept()
