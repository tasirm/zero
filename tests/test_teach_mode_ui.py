"""Teach Mode in-app UI: settings tab, tray entry, voice routing.

Regression coverage for "built the .exe but cannot find Teach Mode anywhere":
the feature shipped CLI-only in PR #2, so these tests pin the discoverable
surfaces (Settings -> Teach Mode tab, tray menu, "teach mode kholo").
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


def _dialog(tmp_path, on_run_skill=None):
    from zero_app.config import AppConfig
    from zero_app.quota import QuotaGuard
    from zero_app.settings_dialog import SettingsDialog

    return SettingsDialog(
        AppConfig(),
        QuotaGuard(),
        lambda *_: None,
        initial_tab=5,
        skill_store_dir=tmp_path / "skills",
        on_run_skill=on_run_skill,
    )


def test_teach_mode_tab_exists_after_macros(qapp, tmp_path):
    from zero_app.settings_dialog import TAB_ABOUT, TAB_TEACH

    dlg = _dialog(tmp_path)
    labels = [dlg.tabs.tabText(i) for i in range(dlg.tabs.count())]
    assert labels == [
        "Models & $0", "API Keys", "Voice & Extras", "Safety & Privacy",
        "Macros & Notes", "Teach Mode", "History & Latency",
        "Diagnostics", "About",
    ]
    assert dlg.tabs.currentIndex() == TAB_TEACH == 5
    assert TAB_ABOUT == 8
    # Empty state explains the feature in plain words.
    assert dlg.teach_list.count() == 0
    assert dlg.teach_empty_lbl.isVisibleTo(dlg) or not dlg.teach_empty_lbl.isHidden()
    dlg.close()


def test_create_save_list_preview_delete_flow(qapp, tmp_path):
    dlg = _dialog(tmp_path)
    dlg.teach_name_edit.setText("Morning news")
    dlg.teach_desc_edit.setText("Check the weather")
    dlg.teach_commands_edit.setPlainText(
        "open chrome\nclick search box\ntype weather today\npress enter"
    )
    # Live preview shows parsed semantic steps before saving.
    preview = dlg.teach_preview_edit.toPlainText()
    assert "chrome" in preview and "search" in preview

    assert dlg.save_teach_skill() is True
    assert dlg.teach_list.count() == 1
    assert "Morning news" in dlg.teach_list.item(0).text()
    assert "4 steps" in dlg.teach_list.item(0).text()
    assert "Check the weather" in dlg.teach_list.item(0).text()
    assert (tmp_path / "skills" / "morning-news.zero-skill").exists()

    # Selecting loads steps back into the form.
    dlg._clear_teach_form()
    dlg.teach_list.setCurrentRow(0)
    assert dlg.teach_name_edit.text() == "Morning news"
    assert "press enter" in dlg.teach_commands_edit.toPlainText()

    # Replay preview is a dry-run: text only, no execution callback.
    text = dlg.preview_replay()
    assert "dry-run only" in text and "nothing was clicked" in text

    assert dlg.delete_selected_skill(confirm=False) is True
    assert dlg.teach_list.count() == 0
    dlg.close()


def test_save_requires_name_and_steps(qapp, tmp_path):
    dlg = _dialog(tmp_path)
    assert dlg.save_teach_skill() is False
    dlg.teach_name_edit.setText("Half taught")
    assert dlg.save_teach_skill() is False
    assert dlg.teach_list.count() == 0
    dlg.close()


def test_export_import_roundtrip_and_tamper_rejected(qapp, tmp_path):
    dlg = _dialog(tmp_path)
    dlg.teach_name_edit.setText("Share me")
    dlg.teach_commands_edit.setPlainText("open notepad\ntype hello")
    assert dlg.save_teach_skill() is True

    exported = dlg.export_selected_skill(str(tmp_path / "share-me.zero-skill"))
    assert exported and os.path.exists(exported)

    other = _dialog(tmp_path / "other")
    assert other.import_skill_file(exported) is True
    assert other.teach_list.count() == 1
    assert "Share me" in other.teach_list.item(0).text()

    # Tampered package must be rejected with a clear failure, not imported.
    import json

    package = json.loads(open(exported, encoding="utf-8").read())
    package["payload"]["steps"][0]["intent"] = "open calculator"
    tampered = tmp_path / "tampered.zero-skill"
    tampered.write_text(json.dumps(package), encoding="utf-8")
    fresh = _dialog(tmp_path / "fresh")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(
            "zero_app.settings_dialog.QMessageBox.warning",
            staticmethod(lambda *a, **k: None),
        )
        assert fresh.import_skill_file(str(tampered)) is False
    assert fresh.teach_list.count() == 0
    dlg.close(); other.close(); fresh.close()


def test_run_feeds_steps_through_callback(qapp, tmp_path):
    ran: list[list[str]] = []
    dlg = _dialog(tmp_path, on_run_skill=ran.append)
    dlg.teach_name_edit.setText("Runner")
    dlg.teach_commands_edit.setPlainText("open chrome\npress enter")
    assert dlg.save_teach_skill() is True
    assert dlg.teach_run_btn.isEnabled()
    with pytest.MonkeyPatch.context() as mp:
        from PySide6.QtWidgets import QMessageBox

        mp.setattr(
            "zero_app.settings_dialog.QMessageBox.question",
            staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes),
        )
        assert dlg.run_selected_skill() is True
    assert ran == [["open chrome", "press enter"]]


def test_voice_routing_opens_teach_mode():
    from zero_app.local_router import parse_local_intent

    for phrase in ("teach mode", "open teach mode", "teach mode kholo",
                   "teach mode khol do", "zero teach mode",
                   "open teach mode in zero"):
        intent = parse_local_intent(phrase)
        assert intent is not None and intent.kind == "self_command", phrase
        assert intent.args["action"] == "teach", phrase


def test_tray_and_tab_index_wiring_in_source():
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    app_src = (root / "zero_app" / "app.py").read_text(encoding="utf-8")
    assert '"Teach Mode...", lambda: self.open_settings(5)' in app_src
    assert '"About Zero...", lambda: self.open_settings(8)' in app_src
    assert '"teach": 5' in app_src
    popover_src = (root / "zero_app" / "popover.py").read_text(encoding="utf-8")
    assert "on_open_settings(6)" in popover_src  # History shifted by Teach tab
