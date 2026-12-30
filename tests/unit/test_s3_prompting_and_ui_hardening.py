"""Section 3.4 & 3.5 tests: PyInstaller prompt loading, hash integrity, and Settings UI."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.prompting import (
    PromptVersionManager,
    SystemPromptManager,
    compute_prompt_sha256,
)
from aura.ui.widgets.settings_page import SettingsPage


def _ensure_qt_app() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def test_s3_4_master_prompt_loads_cleanly_in_venv_without_fallback() -> None:
    mgr = SystemPromptManager()
    tpl = mgr.get_active_template()
    assert mgr.used_fallback is False
    assert tpl.version == "1.0.0"
    assert tpl.source_path is not None
    assert Path(tpl.source_path).is_file()
    assert Path(tpl.source_path).name == "master_v1.0.0.md"
    assert tpl.content_sha256 == compute_prompt_sha256(tpl.content)


def test_s3_4_master_prompt_resolves_pyinstaller_internal_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_template = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "aura"
        / "prompting"
        / "templates"
        / "master_v1.0.0.md"
    )
    assert real_template.is_file()

    # Simulate a frozen PyInstaller 6+ onedir layout where __file__ dir has no templates/
    fake_dist = tmp_path / "dist" / "AURA-AI"
    internal_tpl_dir = fake_dist / "_internal" / "aura" / "prompting" / "templates"
    internal_tpl_dir.mkdir(parents=True)
    bundled_file = internal_tpl_dir / "master_v1.0.0.md"
    bundled_file.write_text(real_template.read_text(encoding="utf-8"), encoding="utf-8")

    fake_exe = fake_dist / "AURA-AI.exe"
    fake_exe.write_bytes(b"")

    import aura.prompting.manager as pm_mod

    monkeypatch.setattr(pm_mod, "__file__", str(tmp_path / "empty_pkg" / "manager.py"))
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(fake_exe))
    monkeypatch.delattr(sys, "_MEIPASS", raising=False)

    mgr = SystemPromptManager()
    tpl = mgr.get_active_template()

    assert mgr.used_fallback is False
    assert tpl.version == "1.0.0"
    assert tpl.source_path == str(bundled_file)
    assert tpl.content_sha256 == compute_prompt_sha256(
        real_template.read_text(encoding="utf-8").strip()
    )


def test_s3_4_persisted_fallback_recovers_automatically_when_master_template_is_available(
    tmp_path: Path,
) -> None:
    store_file = tmp_path / "prompt_versions.json"

    # First launch with missing templates_dir persists v1.0.0-fallback
    vm1 = PromptVersionManager(store_path=store_file)
    mgr1 = SystemPromptManager(templates_dir=tmp_path / "missing_templates", version_manager=vm1)
    assert mgr1.used_fallback is True
    assert mgr1.get_active_template().version == "1.0.0-fallback"
    assert store_file.is_file()

    # Second launch with real default templates must recover from sticky fallback
    vm2 = PromptVersionManager(store_path=store_file)
    mgr2 = SystemPromptManager(version_manager=vm2)
    tpl2 = mgr2.get_active_template()
    assert mgr2.used_fallback is False
    assert tpl2.version == "1.0.0"
    assert tpl2.source_path is not None and Path(tpl2.source_path).is_file()


def test_s3_5_prompt_version_store_rejects_tampered_sha256_on_reload(tmp_path: Path) -> None:
    store_file = tmp_path / "prompt_versions.json"
    vm1 = PromptVersionManager(store_path=store_file)
    mgr1 = SystemPromptManager(version_manager=vm1)
    original_sha = mgr1.get_active_template().content_sha256

    # Tamper with stored content without updating content_sha256
    payload = json.loads(store_file.read_text(encoding="utf-8"))
    payload["versions"][0]["content"] += "\nTAMPERED"
    store_file.write_text(json.dumps(payload), encoding="utf-8")

    # Reload must fail closed (clear tampered state) and SystemPromptManager reloads verified master
    vm2 = PromptVersionManager(store_path=store_file)
    assert vm2.list_versions() == ()

    mgr2 = SystemPromptManager(version_manager=vm2)
    assert mgr2.used_fallback is False
    assert mgr2.get_active_template().content_sha256 == original_sha


def test_s3_5_settings_ui_displays_version_hash_count_and_full_hash_tooltip(
    tmp_path: Path,
) -> None:
    _ensure_qt_app()
    vm = PromptVersionManager(store_path=tmp_path / "prompt_versions.json")
    mgr = SystemPromptManager(version_manager=vm)
    tpl = mgr.get_active_template()

    # Register a second version and activate it to confirm live hash/count updates
    new_content = tpl.content + "\n\nAdditional verified instruction."
    new_rec = vm.register_version(
        prompt_id=tpl.prompt_id,
        version="1.1.0",
        content=new_content,
        description="Updated master",
        change_note="Test version bump",
        activate=True,
        validate_master=True,
    )

    page = SettingsPage()
    page.set_prompting_state(prompt_manager=mgr)

    label_text = page._prompt_version_label.text()
    tooltip_text = page._prompt_version_label.toolTip()
    assert "v1.1.0" in label_text
    assert f"sha256:{new_rec.content_sha256[:10]}" in label_text
    assert "2 version(s)" in label_text
    assert "[FALLBACK]" not in label_text
    assert new_rec.content_sha256 in tooltip_text

    # Also verify fallback badge renders clearly when fallback is active
    fb_mgr = SystemPromptManager(templates_dir=tmp_path / "no_templates")
    page.set_prompting_state(prompt_manager=fb_mgr)
    assert "[FALLBACK]" in page._prompt_version_label.text()
    assert "built-in fallback" in page._prompt_version_label.toolTip()
