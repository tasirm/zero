"""Mapped skills: schema, geometry, recorder, replay gates, UI smoke."""

import json

import pytest

from zero_app.mapped_replay import MappedReplayExecutor
from zero_app.teach_mode import (
    MappedRecorder,
    SemanticStep,
    TeachWorkflow,
    export_skill,
    import_skill,
    mapped_click_step,
    normalize_point,
    plan_replay,
    scale_mapped_point,
)

RECT = (0, 0, 1920, 1040)


def _workflow():
    rec = MappedRecorder("Send hello")
    rec.set_label("Send button")
    rec.tap(1820, 940, RECT, app="chrome.exe", window_title="Gmail",
            screen_size=(1920, 1080), dpi_scale=1.0, maximized=True)
    rec.type_text("hello")
    rec.press("enter")
    rec.wait(0.5)
    return rec.build()


def test_schema_roundtrip_and_zoom_default():
    wf = _workflow()
    pkg = export_skill(wf)
    back = import_skill(pkg)
    mp = back.steps[0].mapped
    assert mp is not None
    assert (mp.x, mp.y) == (1820, 940)
    assert mp.zoom_percent == 100
    assert mp.maximized is True
    assert mp.app == "chrome.exe"
    assert back.steps[1].origin == "mapped"
    assert back.steps[1].value == "hello"


def test_old_format_skill_still_imports():
    old = {
        "name": "old", "description": "", "created": 1.0,
        "version": "1.0.0", "author": "",
        "steps": [{"intent": "open chrome", "action": "open",
                   "app": "chrome", "role": "app",
                   "element_text": "chrome", "value": "",
                   "fallback_rect": None, "fallback_center": None,
                   "confidence": 1.0, "wait_for": "", "verify": ""}],
    }
    from zero_app.teach_mode import compute_digest
    pkg = {"manifest": {"format": "zero-skill", "format_version": 1,
                        "digest": compute_digest(old)},
           "payload": old}
    wf = import_skill(pkg)
    assert wf.steps[0].mapped is None
    assert wf.steps[0].origin == "semantic"


def test_geometry_scaling():
    step = mapped_click_step("Send", 1820, 940, RECT, maximized=True)
    mp = step.mapped
    assert normalize_point(1820, 940, RECT) == pytest.approx(
        (1820 / 1920, 940 / 1040))
    # Same rect: exact absolute.
    assert scale_mapped_point(mp, RECT) == (1820, 940)
    # Different resolution: normalized scaling.
    x, y = scale_mapped_point(mp, (0, 0, 1280, 720))
    assert x == pytest.approx(1820 / 1920 * 1280, abs=1)
    assert y == pytest.approx(940 / 1040 * 720, abs=1)
    # Secondary monitor offset.
    x, y = scale_mapped_point(mp, (1920, 0, 3840, 1040))
    assert x == 1920 + 1820
    # Clamped inside rect.
    edge = mapped_click_step("Edge", 1919, 1039, RECT)
    x, y = scale_mapped_point(edge.mapped, (0, 0, 800, 600))
    assert 0 <= x < 800 and 0 <= y < 600


def test_recorder_sequence_delete_move():
    rec = MappedRecorder("x")
    rec.tap(10, 10, RECT, label="A", maximized=True)
    rec.type_text("hi")
    rec.tap(20, 20, RECT, label="B", maximized=True)
    assert [s.action for s in rec.steps] == ["click_at", "type", "click_at"]
    assert rec.move(2, -1) is True
    assert [s.action for s in rec.steps] == ["click_at", "click_at", "type"]
    assert rec.delete(0) is True
    assert len(rec.steps) == 2
    assert rec.delete(99) is False


def test_plan_replay_mapped_maximize_and_zoom_warning():
    wf = _workflow()
    plan = plan_replay(wf, [], current_window={
        "rect": (0, 0, 1280, 720), "maximized": False, "zoom_percent": 80})
    first = plan.steps[0]
    assert first.status == "resolved"
    assert first.needs_maximize is True
    assert first.point is not None
    assert "zoom is 80%" in first.warning
    assert "normalized scaling" in first.warning


class FakeDrive:
    def __init__(self):
        self.calls = []

    def click(self, x, y):
        self.calls.append(("click", x, y))

    def scroll(self, x, y, dx=0, dy=0):
        self.calls.append(("scroll", x, y, dy))

    def type_text(self, text, check_hwnd=0):
        self.calls.append(("type", text, check_hwnd))
        return True, ""

    def press(self, combo):
        self.calls.append(("press", combo))


def _executor(drive, window, maximized_window=None, **kw):
    return MappedReplayExecutor(
        drive=drive,
        window_provider=lambda app, title: window,
        ensure_maximized=lambda w: maximized_window,
        sleep=lambda s: None, step_delay_s=0, **kw)


def test_replay_maximizes_resets_zoom_and_clicks_scaled():
    drive = FakeDrive()
    window = {"hwnd": 7, "rect": (100, 100, 1100, 700),
              "title": "Gmail", "app": "chrome.exe", "maximized": False}
    maximized = {"hwnd": 7, "rect": RECT, "title": "Gmail",
                 "app": "chrome.exe", "maximized": True}
    result = _executor(drive, window, maximized).run(_workflow())
    assert result.ok, result.message
    # Browser zoom reset before mapped click, exact point on same rect.
    assert drive.calls[0] == ("press", "ctrl+0")
    assert ("click", 1820, 940) in drive.calls
    assert ("type", "hello", 7) in drive.calls
    assert ("press", "enter") in drive.calls


def test_replay_stops_when_window_missing():
    drive = FakeDrive()
    result = _executor(drive, None).run(_workflow())
    assert result.ok is False
    assert "will not click blindly" in result.message
    assert drive.calls == []


def test_replay_stops_when_cannot_maximize():
    drive = FakeDrive()
    window = {"hwnd": 7, "rect": (0, 0, 800, 600), "title": "Gmail",
              "app": "chrome.exe", "maximized": False}
    result = _executor(drive, window, None).run(_workflow())
    assert result.ok is False
    assert "could not maximize" in result.message
    assert drive.calls == []


def test_replay_zoom_mismatch_non_browser_stops():
    rec = MappedRecorder("x")
    rec.tap(500, 400, RECT, label="OK", app="notepad.exe", maximized=True)
    drive = FakeDrive()
    window = {"hwnd": 3, "rect": RECT, "title": "Notes",
              "app": "notepad.exe", "maximized": True, "zoom_percent": 150}
    result = _executor(drive, window).run(rec.build())
    assert result.ok is False
    assert "zoom is 150%" in result.message
    assert drive.calls == []


def test_replay_policy_confirm_gate():
    drive = FakeDrive()
    window = {"hwnd": 7, "rect": RECT, "title": "Gmail",
              "app": "chrome.exe", "maximized": True}
    result = _executor(
        drive, window,
        policy_check=lambda step: "confirm",
        confirm=lambda step: False).run(_workflow())
    assert result.ok is False
    assert "not confirmed" in result.message


def test_mixed_semantic_and_mapped():
    rec = MappedRecorder("mixed")
    rec.steps.append(SemanticStep(intent="open chrome", action="open",
                                  app="chrome", element_text="chrome"))
    rec.tap(100, 100, RECT, label="Search", app="chrome.exe",
            maximized=True)
    drive = FakeDrive()
    semantic = []
    window = {"hwnd": 7, "rect": RECT, "title": "Chrome",
              "app": "chrome.exe", "maximized": True}
    result = _executor(drive, window,
                       run_semantic=semantic.append).run(rec.build())
    assert result.ok, result.message
    assert semantic == ["open chrome"]
    assert ("click", 100, 100) in drive.calls


# -- UI smoke (offscreen Qt, mirrors test_teach_mode_ui helpers) --

def test_teach_tab_mapped_controls_and_flow(tmp_path):
    pytest.importorskip("PySide6")
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from zero_app.config import AppConfig
    from zero_app.quota import QuotaGuard
    from zero_app.settings_dialog import SettingsDialog

    app = QApplication.instance() or QApplication([])
    dlg = SettingsDialog(
        AppConfig(), QuotaGuard(), lambda cfg, restart: None,
        initial_tab=5, skill_store_dir=tmp_path / "skills")
    assert dlg.map_tap_btn.text().startswith("🎯")
    dlg.teach_name_edit.setText("Mapped hello")
    dlg.mapped_label_edit.setText("Send button")
    ctx = {"hwnd": 7, "rect": RECT, "title": "Gmail", "app": "chrome.exe",
           "maximized": True, "screen_size": (1920, 1080),
           "dpi_scale": 1.0, "zoom_percent": 100}
    assert dlg.record_mapped_tap(1820, 940, context=ctx) is True
    assert "1820,940" in dlg.teach_status_lbl.text()
    assert "zoom 100%" in dlg.teach_status_lbl.text()
    dlg.mapped_type_edit.setText("hello")
    assert dlg.add_mapped_type_step() is True
    dlg.mapped_key_edit.setText("enter")
    assert dlg.add_mapped_key_step() is True
    assert dlg.mapped_list.count() == 3
    assert "🎯 click" in dlg.mapped_list.item(0).text()
    assert dlg.save_teach_skill() is True
    assert "(1 total)" in dlg.teach_count_lbl.text()
    # Reload: mapped steps preserved in draft list.
    dlg._clear_teach_form()
    assert dlg.mapped_list.count() == 0
    dlg.teach_list.setCurrentRow(0)
    assert dlg.mapped_list.count() == 3
    preview = dlg.preview_replay()
    assert "ghost marker at 1820,940" in preview
    dlg.close()
