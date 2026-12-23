from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import QApplication

from aura.prompting.episodic import EpisodicStore
from aura.prompting.profiles import ProfileCategory, UserProfileManager
from aura.ui.widgets.settings_page import SettingsPage


def _list_texts(page: SettingsPage) -> list[str]:
    return [
        page._episodic_briefs_list.item(i).text()
        for i in range(page._episodic_briefs_list.count())
    ]


def test_settings_page_episodic_preview_handles_unattached_empty_and_switching(
    tmp_path: Path,
) -> None:
    _app = QApplication.instance() or QApplication([])
    page = SettingsPage()
    store = EpisodicStore(tmp_path / "episodic_ui.db")
    profile_mgr = UserProfileManager(db_path=tmp_path / "profiles_ui.db", seed_defaults=True)
    try:
        # Unattached state
        assert not page._episodic_project_combo.isEnabled()
        assert _list_texts(page) == ["Episodic memory store not attached."]

        # Attached but empty
        page.set_prompting_state(profile_manager=profile_mgr, episodic_store=store)
        assert not page._episodic_project_combo.isEnabled()
        assert _list_texts(page) == ["No episodic briefs saved yet."]

        # Snapshot existing confirmed profile entry to confirm zero side effects
        before_name = profile_mgr.get_entry(ProfileCategory.IDENTITY, "preferred_name")

        # Save briefs across two isolated projects
        store.save_session_brief(
            "aura_ai",
            "Completed Layer 2 auto-save wiring.",
            open_items=("Verify Ollama lifecycle",),
        )
        store.save_session_brief(
            "cloudlens_ai",
            "Passed backend unit suite.",
        )

        # Updating diagnostics alone keeps episodic_store attached and refreshes
        page.set_prompting_state(profile_manager=profile_mgr)
        assert page._episodic_project_combo.isEnabled()
        projects = [
            page._episodic_project_combo.itemText(i)
            for i in range(page._episodic_project_combo.count())
        ]
        assert projects == ["aura_ai", "cloudlens_ai"]

        aura_items = _list_texts(page)
        assert len(aura_items) == 1
        assert "Completed Layer 2 auto-save wiring." in aura_items[0]
        assert "Verify Ollama lifecycle" in aura_items[0]
        assert "Passed backend unit suite." not in aura_items[0]

        # Switching project shows only matching briefs
        page._episodic_project_combo.setCurrentText("cloudlens_ai")
        cl_items = _list_texts(page)
        assert len(cl_items) == 1
        assert "Passed backend unit suite." in cl_items[0]
        assert "Layer 2" not in cl_items[0]

        # Refresh keeps the selected project and loads new briefs
        store.save_session_brief("cloudlens_ai", "Reviewed live AWS KMS billing.")
        page.refresh_episodic_briefs()
        assert page._episodic_project_combo.currentText() == "cloudlens_ai"
        refreshed = _list_texts(page)
        assert len(refreshed) == 2
        assert any("Reviewed live AWS KMS billing." in item for item in refreshed)

        # Confirmed profile entries remain untouched
        after_name = profile_mgr.get_entry(ProfileCategory.IDENTITY, "preferred_name")
        assert after_name == before_name
    finally:
        page.close()
        page.deleteLater()
        store.close()
        profile_mgr.close()

def test_main_window_settings_tab_auto_refreshes_episodic_briefs(tmp_path: Path) -> None:
    import logging
    import os

    from aura.core.application import Application
    from aura.core.config import Settings
    from aura.ui import AsyncBackendBridge, MainWindow

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    _qapp = QApplication.instance() or QApplication([])
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.ui.settings_nav_sync"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge, enable_tray=False)
    try:
        store = app.prompt_context_builder.episodic_store
        assert store is not None

        # First brief saved without manually calling _sync_prompting_settings()
        store.save_session_brief("aura_ai", "First brief auto-loaded on Settings tab open.")
        window.select_page("settings")
        first_view = _list_texts(window.settings_page)
        assert any("First brief auto-loaded on Settings tab open." in item for item in first_view)

        # Second brief appears after leaving and re-entering Settings
        store.save_session_brief("aura_ai", "Second brief picked up on tab revisit.")
        window.select_page("chat")
        window.select_page("settings")
        second_view = _list_texts(window.settings_page)
        assert any("Second brief picked up on tab revisit." in item for item in second_view)
    finally:
        window.close()
        bridge.stop()
