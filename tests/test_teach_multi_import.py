"""Multi-skill import: many .zero-skill files and/or .zip packs at once."""

from __future__ import annotations

import json
import os
import zipfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

from zero_app.teach_mode import (
    SkillStore,
    TeachRecorder,
    export_skill,
    import_skills,
)


def _skill_file(tmp_path, name, steps=("open chrome", "press enter")):
    rec = TeachRecorder(name, description=f"{name} desc", author="test")
    for step in steps:
        rec.add_command(step)
    path = tmp_path / f"{name.lower().replace(' ', '-')}.zero-skill"
    export_skill(rec.build(), path)
    return path


def _tampered(path):
    package = json.loads(path.read_text(encoding="utf-8"))
    package["payload"]["steps"][0]["intent"] = "open calculator"
    path.write_text(json.dumps(package), encoding="utf-8")
    return path


def test_import_multiple_files(tmp_path):
    store = SkillStore(tmp_path / "store")
    files = [_skill_file(tmp_path, n) for n in ("Alpha", "Beta", "Gamma")]
    result = import_skills(store, files)
    assert result.imported == ["Alpha", "Beta", "Gamma"]
    assert not result.skipped and not result.errors
    assert store.list_names() == ["Alpha", "Beta", "Gamma"]
    assert result.summary().startswith("Imported 3")


def test_zip_pack_ignores_readme_and_imports_all(tmp_path):
    store = SkillStore(tmp_path / "store")
    pack = tmp_path / "pack.zip"
    with zipfile.ZipFile(pack, "w") as z:
        z.writestr("README.md", "# skills pack")
        for name in ("One", "Two"):
            z.write(_skill_file(tmp_path, name), f"{name.lower()}.zero-skill")
    result = import_skills(store, [pack])
    assert sorted(result.imported) == ["One", "Two"]
    assert not result.errors


def test_zip_traversal_and_tampered_reported_others_import(tmp_path):
    store = SkillStore(tmp_path / "store")
    good = _skill_file(tmp_path, "Good")
    bad = _tampered(_skill_file(tmp_path, "Bad"))
    pack = tmp_path / "pack.zip"
    with zipfile.ZipFile(pack, "w") as z:
        z.write(good, "good.zero-skill")
        z.write(bad, "bad.zero-skill")
        z.writestr("../evil.zero-skill", good.read_text(encoding="utf-8"))
    result = import_skills(store, [pack])
    assert result.imported == ["Good"]
    labels = [src for src, _ in result.errors]
    assert any("bad.zero-skill" in src for src in labels)
    assert any("evil.zero-skill" in src for src in labels)
    assert store.list_names() == ["Good"]
    assert not (tmp_path / "evil.zero-skill").exists()


def test_duplicates_skipped_existing_and_within_batch(tmp_path):
    store = SkillStore(tmp_path / "store")
    first = _skill_file(tmp_path, "Same Name")
    assert import_skills(store, [first]).imported == ["Same Name"]
    # Existing in store + duplicate within the same batch: both skipped.
    result = import_skills(store, [first, first])
    assert result.imported == []
    assert len(result.skipped) == 2
    assert "skipped 2 duplicates" in result.summary()
    # Overwrite is explicit opt-in only.
    assert import_skills(store, [first], overwrite=True).imported == ["Same Name"]


def test_mixed_success_failure_summary(tmp_path):
    store = SkillStore(tmp_path / "store")
    good = _skill_file(tmp_path, "Works")
    bad = _tampered(_skill_file(tmp_path, "Broken"))
    result = import_skills(store, [good, bad, tmp_path / "notes.txt"])
    assert result.imported == ["Works"]
    assert len(result.errors) == 2
    summary = result.summary()
    assert summary.startswith("Imported 1")
    assert "2 failed" in summary


# ---------------- UI (offscreen Qt) ----------------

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
        AppConfig(), QuotaGuard(), lambda *_: None,
        initial_tab=5, skill_store_dir=tmp_path / "skills",
    )


def test_ui_batch_import_zip_and_summary(qapp, tmp_path):
    pack = tmp_path / "zero-skills-pack.zip"
    with zipfile.ZipFile(pack, "w") as z:
        z.writestr("README.md", "hi")
        for name in ("Morning News", "Weather"):
            z.write(_skill_file(tmp_path, name), f"{name}.zero-skill")
    dlg = _dialog(tmp_path)
    assert dlg.import_skill_files([str(pack)]) is True
    assert dlg.teach_list.count() == 2
    assert "Imported 2" in dlg.teach_status_lbl.text()
    # Re-importing the same pack skips duplicates, imports nothing new.
    assert dlg.import_skill_files([str(pack)]) is False
    assert dlg.teach_list.count() == 2
    assert "skipped 2 duplicates" in dlg.teach_status_lbl.text()
    dlg.close()


def test_ui_single_file_import_still_works(qapp, tmp_path):
    dlg = _dialog(tmp_path)
    path = _skill_file(tmp_path, "Solo")
    assert dlg.import_skill_file(str(path)) is True
    assert dlg.teach_list.count() == 1
    dlg.close()
