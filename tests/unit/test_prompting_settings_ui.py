"""Unit tests for Milestone 10: SettingsPage Prompting & Personalization UI integration."""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication

from aura.prompting import (
    ContextBuilder,
    ProfileCategory,
    PromptOptimizer,
    SystemPromptManager,
    UserProfileManager,
)
from aura.ui.widgets.settings_page import SettingsPage


def _ensure_qt_app() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def test_settings_page_displays_prompting_state_and_persists_profile_edits(
    tmp_path: Path,
) -> None:
    _ensure_qt_app()
    prompt_mgr = SystemPromptManager()
    profile_mgr = UserProfileManager(db_path=tmp_path / "profiles.db", seed_defaults=True)
    builder = ContextBuilder(prompt_manager=prompt_mgr, profile_manager=profile_mgr)
    optimizer = PromptOptimizer()
    bundle = builder.build_sync(user_message="Explain AURA AI PolicyEngine", model_id="gemma3:4b")
    optimized = optimizer.optimize(
        bundle=bundle,
        current_user_message="Explain AURA AI PolicyEngine",
        model_id="gemma3:4b",
    )

    page = SettingsPage()
    page.set_prompting_state(
        prompt_manager=prompt_mgr,
        profile_manager=profile_mgr,
        diagnostics=optimized.diagnostics,
    )

    assert "1.0.0" in page._prompt_version_label.text()
    assert page._profile_name_input.text() == "Aman"
    assert page._projects_list.count() >= 1
    assert "aura_ai" in page._projects_list.item(0).text()
    assert "aura_ai" in page._context_diag_label.text()

    page._profile_semester_input.setText("Fourth semester")
    assert page.save_profile_updates() is True

    updated = profile_mgr.get_entry(ProfileCategory.EDUCATION, "last_recorded_semester")
    assert updated is not None
    assert updated.value == "Fourth semester"
    assert updated.user_confirmed is True
