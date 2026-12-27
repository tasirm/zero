"""Settings/Teach UX: popover minimise, hide-on-tap, multi-point, resize.

User requests: main window minimises when Settings opens; Settings
disappears while tapping mapped points and returns after; multi-point
mapping (many taps in one session); easy resize from all sides.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")

CTX = {"hwnd": 1, "rect": (0, 0, 1920, 1040), "title": "Gmail",
       "app": "chrome.exe", "maximized": True,
       "screen_size": (1920, 1080), "dpi_scale": 1.0, "zoom_percent": 100}


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _dialog(tmp_path):
    from zero_app.config import AppConfig
    from zero_app.quota import QuotaGuard
    from zero_app.settings_dialog import SettingsDialog

    return SettingsDialog(
        AppConfig(), QuotaGuard(), lambda *_: None,
        initial_tab=5, skill_store_dir=tmp_path / "skills")


@pytest.fixture()
def maximized_context(monkeypatch):
    import zero_app.win_platform as wp

    monkeypatch.setattr(wp, "mapped_window_context",
                        lambda x, y: dict(CTX))
    return CTX


# ---------------- 1. Main window minimises for Settings ----------------

class _FakePopover:
    def __init__(self, visible=True):
        self._visible = visible
        self.calls = []

    def isVisible(self):
        return self._visible

    def hide(self):
        self._visible = False
        self.calls.append("hide")

    def show(self):
        self._visible = True
        self.calls.append("show")

    def raise_(self):
        self.calls.append("raise")

    def activateWindow(self):
        self.calls.append("activate")


def test_popover_minimises_and_restores():
    from zero_app.settings_dialog import minimized_popover

    pop = _FakePopover(visible=True)
    with minimized_popover(pop):
        assert pop.isVisible() is False  # minimised while Settings open
    assert pop.isVisible() is True
    assert pop.calls == ["hide", "show", "raise", "activate"]


def test_hidden_popover_is_not_resurrected():
    from zero_app.settings_dialog import minimized_popover

    pop = _FakePopover(visible=False)  # tray-only usage
    with minimized_popover(pop):
        assert pop.isVisible() is False
    assert pop.isVisible() is False
    assert pop.calls == []


def test_popover_restores_on_exception():
    from zero_app.settings_dialog import minimized_popover

    pop = _FakePopover(visible=True)
    with pytest.raises(RuntimeError):
        with minimized_popover(pop):
            raise RuntimeError("dialog blew up")
    assert pop.isVisible() is True


# ---------------- 2. Settings hides while tapping ----------------

def test_settings_hides_for_tap_and_returns(qapp, tmp_path,
                                             maximized_context):
    dlg = _dialog(tmp_path)
    dlg.show()
    assert dlg.isVisible()
    dlg.mapped_label_edit.setText("Send button")
    dlg.start_mapping("click_at")
    assert not dlg.isVisible()          # disappeared for free tapping
    overlay = dlg._tap_overlay
    assert overlay is not None and overlay.isVisible()
    overlay._on_tap(1820, 940)          # simulate the tap
    assert dlg.isVisible()              # settings came back
    assert len(dlg._mapped_recorder.steps) == 1
    assert dlg._mapped_recorder.steps[0].element_text == "Send button"
    assert dlg.tabs.currentIndex() == 5  # same tab/form state
    dlg.close()


def test_settings_returns_on_tap_cancel(qapp, tmp_path):
    dlg = _dialog(tmp_path)
    dlg.show()
    dlg.start_mapping("click_at")
    assert not dlg.isVisible()
    dlg._tap_overlay._on_cancel()       # Esc
    assert dlg.isVisible()
    assert "cancelled" in dlg.teach_status_lbl.text()
    assert len(dlg._mapped_recorder.steps) == 0
    dlg.close()


def test_settings_returns_on_tap_exception(qapp, tmp_path, monkeypatch):
    dlg = _dialog(tmp_path)
    dlg.show()
    dlg.start_mapping("click_at")
    assert not dlg.isVisible()
    monkeypatch.setattr(
        dlg, "record_mapped_tap",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    dlg._tap_overlay._on_tap(10, 10)    # must not strand the dialog hidden
    assert dlg.isVisible()
    assert "Mapping failed" in dlg.teach_status_lbl.text()
    dlg.close()


# ---------------- 3. Multi-point mapping ----------------

def test_multipoint_session_adds_numbered_steps(qapp, tmp_path,
                                                 maximized_context):
    dlg = _dialog(tmp_path)
    dlg.show()
    dlg.mapped_label_edit.setText("Spot")
    dlg.start_multipoint()
    assert not dlg.isVisible()          # settings hidden for the session
    overlay = dlg._tap_overlay
    for x, y in [(100, 100), (500, 300), (1820, 940)]:
        label = dlg._on_multipoint_tap(x, y)
        assert label
        overlay.markers.append((x, y, label))
    assert [s.element_text for s in dlg._mapped_recorder.steps] == [
        "Spot 1", "Spot 2", "Spot 3"]
    assert len(overlay.markers) == 3
    overlay.finish()                    # Enter/Done/Esc all land here
    assert dlg.isVisible()              # settings back, points kept
    assert len(dlg._mapped_recorder.steps) == 3
    assert "3 point(s) mapped" in dlg.teach_status_lbl.text()
    assert dlg.mapped_list.count() == 3
    dlg.close()


def test_multipoint_overlay_tap_and_esc_keeps_points(qapp):
    from PySide6.QtCore import QPointF, Qt
    from PySide6.QtGui import QKeyEvent, QMouseEvent

    from zero_app.settings_dialog import _TapCaptureOverlay

    tapped, finished = [], []
    overlay = _TapCaptureOverlay(
        on_tap=lambda x, y: tapped.append((x, y)) or f"Spot {len(tapped)}",
        multi=True, on_finish=lambda markers: finished.append(markers))
    overlay.show()
    for x, y in [(50, 60), (70, 80)]:
        event = QMouseEvent(
            QMouseEvent.Type.MouseButtonPress, QPointF(x, y),
            QPointF(x, y), Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        overlay.mousePressEvent(event)
    assert tapped == [(50, 60), (70, 80)]
    assert [m[2] for m in overlay.markers] == ["Spot 1", "Spot 2"]
    assert overlay.isVisible()          # stays up between taps
    overlay.keyPressEvent(QKeyEvent(
        QKeyEvent.Type.KeyPress, Qt.Key.Key_Escape,
        Qt.KeyboardModifier.NoModifier))
    assert finished and len(finished[0]) == 2  # Esc keeps points
    assert not overlay.isVisible()


def test_multipoint_not_maximized_prompt_once_per_window(
        qapp, tmp_path, monkeypatch):
    import zero_app.win_platform as wp
    from PySide6.QtWidgets import QMessageBox

    ctx = dict(CTX, maximized=False)
    monkeypatch.setattr(wp, "mapped_window_context", lambda x, y: dict(ctx))
    prompts = []
    monkeypatch.setattr(
        QMessageBox, "question",
        lambda *a, **k: prompts.append(1) or QMessageBox.StandardButton.No)

    dlg = _dialog(tmp_path)
    dlg.show()
    dlg.start_multipoint()
    # First tap on a non-maximized window prompts once, records anyway (No),
    # and resumes the overlay; second tap on same window does not re-prompt.
    assert dlg._on_multipoint_tap(100, 100) is False  # resumed overlay path
    assert len(prompts) == 1
    assert len(dlg._mapped_recorder.steps) == 1
    assert not dlg.isVisible()          # back to tapping
    assert dlg._on_multipoint_tap(200, 200)
    assert len(prompts) == 1
    assert len(dlg._mapped_recorder.steps) == 2
    dlg._tap_overlay.finish()
    assert dlg.isVisible()
    dlg.close()


# ---------------- 4. Easy resize from all sides ----------------

def test_resize_hit_zones_all_sides_and_corners():
    from zero_app.settings_dialog import resize_hit_zone

    size = (840, 640)
    assert resize_hit_zone((5, 320), size) == "left"
    assert resize_hit_zone((835, 320), size) == "right"
    assert resize_hit_zone((420, 5), size) == "top"
    assert resize_hit_zone((420, 635), size) == "bottom"
    assert resize_hit_zone((5, 5), size) == "top-left"
    assert resize_hit_zone((835, 5), size) == "top-right"
    assert resize_hit_zone((5, 635), size) == "bottom-left"
    assert resize_hit_zone((835, 635), size) == "bottom-right"
    assert resize_hit_zone((420, 320), size) is None      # centre: no grab
    assert resize_hit_zone((-5, 320), size) is None       # outside
    assert resize_hit_zone((11, 320), size) is None       # past 10px band


def test_resized_geometry_math_and_min_clamp():
    from zero_app.settings_dialog import resized_geometry

    start = (12, 100, 840, 640)
    assert resized_geometry(start, "right", 60, 0) == (12, 100, 900, 640)
    assert resized_geometry(start, "bottom", 0, 40) == (12, 100, 840, 680)
    # Left drag: right edge fixed.
    assert resized_geometry(start, "left", -60, 0) == (-48, 100, 900, 640)
    assert resized_geometry(start, "left", 60, 0) == (72, 100, 780, 640)
    # Top drag: bottom edge fixed.
    assert resized_geometry(start, "top", 0, -40) == (12, 60, 840, 680)
    # Corners combine both axes.
    assert resized_geometry(start, "bottom-right", 60, 40) == (12, 100, 900, 680)
    assert resized_geometry(start, "top-left", -60, -40) == (-48, 60, 900, 680)
    # Min-size clamp keeps the fixed edge fixed.
    x, y, w, h = resized_geometry(start, "left", 500, 0)
    assert w == 700 and x + w == 12 + 840
    x, y, w, h = resized_geometry(start, "top", 0, 500)
    assert h == 500 and y + h == 100 + 640
    assert resized_geometry(start, "right", -500, 0)[2] == 700
    assert resized_geometry(start, "bottom", 0, -500)[3] == 500


def test_dialog_resize_drag_and_left_placement_kept(qapp, tmp_path):
    from PySide6.QtCore import QPoint

    dlg = _dialog(tmp_path)
    dlg.show()
    geo = dlg.geometry()
    # Left-side placement from PR #12 still applies on first show.
    assert geo.x() <= 24
    # Drag the right edge wider via the dialog's resize handlers.
    start = QPoint(geo.x() + geo.width() - 5, geo.y() + 200)
    assert dlg._resize_press(start) is True
    assert dlg._resize_zone == "right"
    assert dlg._resize_move(QPoint(start.x() + 80, start.y())) is True
    assert dlg.width() == geo.width() + 80
    assert dlg._resize_release() is True
    # Hide/show (tap capture cycle) must not snap size/position back.
    resized = dlg.geometry()
    dlg.hide()
    dlg.show()
    assert dlg.geometry() == resized
    dlg.close()
