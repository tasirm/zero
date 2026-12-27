"""Settings resize fix: smaller default, all-edge drag resize, remembered size.

Root cause fixed: tab content minimum heights (~700px Teach, more under
Windows scaling) forced the dialog near full screen height and blocked
shrinking; edge bands mixed client/frame coordinates and child widgets
could eat the mouse events.
"""

from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

pytest.importorskip("PySide6")


@pytest.fixture(scope="module")
def qapp():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _dialog(tmp_path, name="geo.json"):
    from zero_app.config import AppConfig
    from zero_app.quota import QuotaGuard
    from zero_app.settings_dialog import SettingsDialog

    return SettingsDialog(
        AppConfig(), QuotaGuard(), lambda *_: None,
        initial_tab=5, skill_store_dir=tmp_path / "skills",
        geometry_path=tmp_path / name)


def _mouse(qapp, target, etype, gx, gy, buttons=True):
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    btn = Qt.MouseButton.LeftButton if buttons else Qt.MouseButton.NoButton
    event = QMouseEvent(etype, QPointF(gx, gy), QPointF(gx, gy),
                        btn, btn, Qt.KeyboardModifier.NoModifier)
    qapp.sendEvent(target, event)
    qapp.processEvents()


# ---------------- Default size: not full height ----------------

def test_default_geometry_1080p_not_full_height():
    from zero_app.settings_dialog import default_settings_geometry

    x, y, w, h = default_settings_geometry((0, 0, 1920, 1040))
    assert (x, w, h) == (12, 840, 720)
    assert y == 160  # vertically centred, desktop visible top+bottom
    assert y > 0 and y + h < 1040


def test_default_geometry_small_screen_margins():
    from zero_app.settings_dialog import default_settings_geometry

    x, y, w, h = default_settings_geometry((0, 0, 1366, 728))
    assert h == int(728 * 0.85) == 618
    assert y >= 12 and y + h <= 728 - 12


def test_default_geometry_remembered_clamped():
    from zero_app.settings_dialog import default_settings_geometry

    assert default_settings_geometry(
        (0, 0, 1920, 1040), (100, 50, 900, 800)) == (100, 50, 900, 800)
    x, y, w, h = default_settings_geometry(
        (0, 0, 1920, 1040), (5000, 5000, 300, 200))
    assert (w, h) == (700, 500)  # minimums
    assert x + w <= 1920 - 12 and y + h <= 1040 - 12


def test_dialog_minimum_hint_allows_shrinking(qapp, tmp_path):
    dlg = _dialog(tmp_path)
    hint = dlg.minimumSizeHint()
    assert hint.height() < 500, hint  # was ~797 before scroll-wrapping
    dlg.show()
    qapp.processEvents()
    dlg.resize(700, 500)
    qapp.processEvents()
    assert (dlg.width(), dlg.height()) == (700, 500)
    dlg.close()


# ---------------- Drag resize: every edge and corner ----------------

# zone -> (press offset from frame top-left, drag dx/dy, expected dw/dh sign)
ZONES = {
    "right": ((836, 360), (60, 0)),
    "left": ((4, 360), (-60, 0)),
    "bottom": ((420, 716), (0, 40)),
    "top": ((420, 4), (0, -40)),
    "bottom-right": ((836, 716), (60, 40)),
    "top-left": ((4, 4), (-60, -40)),
    "top-right": ((836, 4), (60, -40)),
    "bottom-left": ((4, 716), (-60, 40)),
}


@pytest.mark.parametrize("zone", sorted(ZONES))
def test_drag_resize_each_edge_and_corner(qapp, tmp_path, zone):
    from PySide6.QtCore import QEvent

    dlg = _dialog(tmp_path, f"{zone}.json")
    dlg.setGeometry(200, 100, 840, 720)
    dlg.show()
    qapp.processEvents()
    dlg.setGeometry(200, 100, 840, 720)
    qapp.processEvents()
    start = dlg.geometry()
    (ox, oy), (dx, dy) = ZONES[zone]
    origin = dlg.mapToGlobal(dlg.rect().topLeft())
    gx, gy = origin.x() + ox, origin.y() + oy
    _mouse(qapp, dlg, QEvent.Type.MouseButtonPress, gx, gy)
    assert dlg._resize_zone == zone
    _mouse(qapp, dlg, QEvent.Type.MouseMove, gx + dx, gy + dy)
    _mouse(qapp, dlg, QEvent.Type.MouseButtonRelease, gx + dx, gy + dy)
    geo = dlg.geometry()
    if "right" in zone:
        assert geo.width() == start.width() + 60
        assert geo.x() == start.x()  # opposite edge fixed
    if "left" in zone:
        assert geo.width() == start.width() + 60
        assert geo.x() + geo.width() == start.x() + start.width()
    if "bottom" in zone:
        assert geo.height() == start.height() + 40
        assert geo.y() == start.y()
    if "top" in zone:
        assert geo.height() == start.height() + 40
        assert geo.y() + geo.height() == start.y() + start.height()
    assert dlg._resize_zone is None
    dlg.close()


def test_drag_resize_via_child_at_edge(qapp, tmp_path):
    """A child widget under the pointer must not eat the edge drag."""
    from PySide6.QtCore import QEvent

    dlg = _dialog(tmp_path)
    dlg.setGeometry(200, 100, 840, 720)
    dlg.show()
    qapp.processEvents()
    dlg.setGeometry(200, 100, 840, 720)
    qapp.processEvents()
    start = dlg.geometry()
    origin = dlg.mapToGlobal(dlg.rect().topLeft())
    gx, gy = origin.x() + start.width() - 4, origin.y() + 360
    _mouse(qapp, dlg.tabs, QEvent.Type.MouseButtonPress, gx, gy)
    assert dlg._resize_zone == "right"
    _mouse(qapp, dlg.tabs, QEvent.Type.MouseMove, gx + 50, gy)
    _mouse(qapp, dlg.tabs, QEvent.Type.MouseButtonRelease, gx + 50, gy)
    assert dlg.geometry().width() == start.width() + 50
    dlg.close()


def test_drag_resize_min_clamp(qapp, tmp_path):
    from PySide6.QtCore import QEvent

    dlg = _dialog(tmp_path)
    dlg.setGeometry(200, 100, 840, 720)
    dlg.show()
    qapp.processEvents()
    dlg.setGeometry(200, 100, 840, 720)
    qapp.processEvents()
    start = dlg.geometry()
    origin = dlg.mapToGlobal(dlg.rect().topLeft())
    gx, gy = origin.x() + start.width() - 4, origin.y() + start.height() - 4
    _mouse(qapp, dlg, QEvent.Type.MouseButtonPress, gx, gy)
    _mouse(qapp, dlg, QEvent.Type.MouseMove, gx - 900, gy - 900)
    _mouse(qapp, dlg, QEvent.Type.MouseButtonRelease, gx - 900, gy - 900)
    geo = dlg.geometry()
    assert geo.width() >= 700 and geo.height() >= 500
    dlg.close()


# ---------------- Remembered size/position ----------------

def test_geometry_remembered_across_dialogs(qapp, tmp_path):
    dlg = _dialog(tmp_path)
    dlg.setGeometry(30, 25, 720, 540)
    dlg.show()
    qapp.processEvents()
    dlg.setGeometry(30, 25, 720, 540)
    dlg.close()  # persists
    qapp.processEvents()

    dlg2 = _dialog(tmp_path)
    dlg2.show()
    qapp.processEvents()
    geo = dlg2.geometry()
    assert (geo.width(), geo.height()) == (720, 540)
    dlg2.close()


def test_tap_hide_show_keeps_geometry(qapp, tmp_path):
    dlg = _dialog(tmp_path)
    dlg.setGeometry(40, 30, 760, 560)
    dlg.show()
    qapp.processEvents()
    dlg.setGeometry(40, 30, 760, 560)
    before = dlg.geometry()
    dlg._hide_for_tap()
    qapp.processEvents()
    assert not dlg.isVisible()
    dlg._restore_after_tap()
    qapp.processEvents()
    assert dlg.isVisible()
    assert dlg.geometry() == before  # no snap-back to left/default
    dlg.close()
