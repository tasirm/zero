"""Teach Mode count + import autosave + Settings left-side placement.

User requests: show total skills present in Teach Mode, autosave imported
skills (and say so), and open the Settings window on the left side of
the screen.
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


def _dialog(tmp_path):
    from zero_app.config import AppConfig
    from zero_app.quota import QuotaGuard
    from zero_app.settings_dialog import SettingsDialog

    return SettingsDialog(
        AppConfig(),
        QuotaGuard(),
        lambda *_: None,
        initial_tab=5,
        skill_store_dir=tmp_path / "skills",
    )


def _skill_file(tmp_path, name="Weather check"):
    from zero_app.teach_mode import TeachRecorder, export_skill, slugify

    recorder = TeachRecorder(name, description="desc")
    recorder.add_command("open chrome")
    recorder.add_command("type weather today")
    path = tmp_path / f"{slugify(name)}.zero-skill"
    export_skill(recorder.build(), path)
    return path


def test_total_count_label_updates(qapp, tmp_path):
    dlg = _dialog(tmp_path)
    assert dlg.teach_count_lbl.text() == "Your taught skills (0 total)"

    dlg.teach_name_edit.setText("Morning news")
    dlg.teach_commands_edit.setPlainText("open chrome")
    assert dlg.save_teach_skill() is True
    assert dlg.teach_count_lbl.text() == "Your taught skills (1 total)"

    assert dlg.import_skill_file(str(_skill_file(tmp_path))) is True
    assert dlg.teach_count_lbl.text() == "Your taught skills (2 total)"
    assert "saved automatically" in dlg.teach_status_lbl.text()
    assert "2 skills total" in dlg.teach_status_lbl.text()

    dlg.teach_list.setCurrentRow(0)
    assert dlg.delete_selected_skill(confirm=False) is True
    assert dlg.teach_count_lbl.text() == "Your taught skills (1 total)"
    assert "1 skill total" in dlg.teach_status_lbl.text()
    dlg.close()


def test_imported_skills_autosave_and_survive_reopen(qapp, tmp_path):
    pack = _skill_file(tmp_path, "Imported one")
    dlg = _dialog(tmp_path)
    assert dlg.import_skill_files([str(pack)]) is True
    status = dlg.teach_status_lbl.text()
    assert "Saved automatically" in status
    assert "1 skill total" in status
    assert "next launch" in status
    # Persisted on disk immediately, without pressing Save Skill.
    assert (tmp_path / "skills" / "imported-one.zero-skill").exists()
    dlg.close()

    # Recreate the dialog on the same store dir: skill + count still there.
    dlg2 = _dialog(tmp_path)
    assert dlg2.teach_list.count() == 1
    assert dlg2.teach_count_lbl.text() == "Your taught skills (1 total)"
    assert "Imported one" in dlg2.teach_list.item(0).text()
    dlg2.close()


def test_left_aligned_geometry():
    from zero_app.settings_dialog import left_aligned_geometry

    # Normal 1920x1080 screen (taskbar excluded), 840x640 dialog.
    x, y, w, h = left_aligned_geometry((0, 0, 1920, 1040), (840, 640))
    assert x == 12
    assert y == (1040 - 640) // 2
    assert (w, h) == (840, 640)

    # Secondary monitor offset to the right.
    x, y, w, h = left_aligned_geometry((1920, 0, 1920, 1040), (840, 640))
    assert x == 1920 + 12
    assert y == (1040 - 640) // 2

    # Dialog larger than screen: clamped, top-aligned with margin.
    x, y, w, h = left_aligned_geometry((0, 0, 800, 600), (840, 640))
    assert (x, y) == (12, 12)
    assert (w, h) == (800 - 24, 600 - 24)

    # Available area starting below a top taskbar.
    x, y, w, h = left_aligned_geometry((0, 48, 1366, 720), (840, 640))
    assert x == 12
    assert y == 48 + (720 - 640) // 2
