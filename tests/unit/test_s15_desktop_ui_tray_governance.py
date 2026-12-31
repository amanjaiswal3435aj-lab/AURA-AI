"""Section 15 governance tests: versions, DPI assets, settings, tray, and mutex."""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon, QImage, QPixmap
from PySide6.QtWidgets import QApplication

from aura import __version__ as AURA_VERSION
from aura.core.application import Application
from aura.core.config import Settings
from aura.prompting import SystemPromptManager
from aura.ui import AsyncBackendBridge, MainWindow
from aura.ui.theme import ThemeMode
from aura.ui.widgets.aurora_login import AuroraLoginScreen
from aura.ui.widgets.settings_page import (
    DesktopPreferences,
    SettingsPage,
    load_desktop_preferences,
    save_desktop_preferences,
)
from aura.ui.widgets.studio_chrome import StudioBrandHeader

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

REPO_ROOT = Path(__file__).resolve().parents[2]


def _qapp() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


def test_s15_1_version_consistency_across_studio_chrome_and_aurora_login() -> None:
    _qapp()
    header = StudioBrandHeader()
    try:
        assert header._subtitle_label.text() == f"Studio Workspace v{AURA_VERSION}"
    finally:
        header.close()

    login = AuroraLoginScreen()
    try:
        assert login._version_label == f"AURA AI v{AURA_VERSION}"
        assert "v1.0.0" not in login._version_label
    finally:
        login.close()


@pytest.mark.parametrize("dpr", [1.0, 1.25, 1.5])
def test_s15_2_login_artwork_and_icon_assets_scale_cleanly_at_dpi(dpr: float) -> None:
    _qapp()
    for rel in (
        "src/aura/ui/assets/aura_login_reference.png",
        "src/aura/ui/assets/aura_static_login_reference.png",
    ):
        asset_path = REPO_ROOT / rel
        assert asset_path.is_file(), f"Missing login asset: {asset_path}"
        img = QImage(str(asset_path))
        assert not img.isNull()
        assert img.width() > 0 and img.height() > 0
        scaled = QPixmap.fromImage(img).scaled(
            int(round(480 * dpr)),
            int(round(300 * dpr)),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        scaled.setDevicePixelRatio(dpr)
        assert not scaled.isNull()
        assert scaled.width() > 0 and scaled.height() > 0

    ico_path = REPO_ROOT / "assets/aura.ico"
    assert ico_path.is_file(), f"Missing icon asset: {ico_path}"
    icon = QIcon(str(ico_path))
    assert not icon.isNull()
    assert len(icon.availableSizes()) >= 4
    pm = icon.pixmap(QSize(32, 32), dpr)
    assert not pm.isNull()
    assert pm.width() >= 32 and pm.height() >= 32


def test_s15_3_settings_page_prompt_version_approved_dirs_and_preferences_roundtrip(
    tmp_path: Path,
) -> None:
    _qapp()
    approved_a = tmp_path / "projects"
    approved_b = tmp_path / "notes"
    approved_a.mkdir()
    approved_b.mkdir()

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path / "aura_data",
        agent_approved_directories=(approved_a, approved_b),
    )
    pm = SystemPromptManager(templates_dir=tmp_path / "aura_data")
    page = SettingsPage()
    try:
        page.set_runtime_settings(settings)
        page.set_prompting_state(prompt_manager=pm)

        assert page._approved_dirs_list.count() == 2
        listed_dirs = {
            page._approved_dirs_list.item(i).text() for i in range(page._approved_dirs_list.count())
        }
        assert str(approved_a) in listed_dirs
        assert str(approved_b) in listed_dirs

        prompt_text = page._prompt_version_label.text()
        assert "v" in prompt_text and "sha256:" in prompt_text

        prefs = DesktopPreferences(
            theme_mode=ThemeMode.LIGHT,
            default_workspace_mode="agent",
            notifications_enabled=False,
            minimize_to_tray=True,
            health_poll_interval_seconds=120.0,
            health_alert_cooldown_seconds=600.0,
            active_window_perception_enabled=True,
        )
        prefs_file = tmp_path / "desktop_preferences.json"
        save_desktop_preferences(prefs_file, prefs)
        reloaded = load_desktop_preferences(prefs_file)
        assert reloaded == prefs

        page.set_preferences(reloaded)
        assert page.current_preferences() == prefs
    finally:
        page.close()


def test_s15_4_tray_minimize_restore_force_quit_and_single_instance_mutex(
    tmp_path: Path,
) -> None:
    _qapp()
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path / "aura_data",
        web_watcher_poll_interval_seconds=0.0,
    )
    aura_app = Application(settings, logging.getLogger("test.aura.s15.tray"))
    bridge = AsyncBackendBridge(aura_app)
    bridge.start()
    window = MainWindow(
        bridge,
        enable_tray=False,
        health_poll_interval_ms=0,
        enable_health_polling=False,
    )
    quit_emitted = False

    def _on_quit() -> None:
        nonlocal quit_emitted
        quit_emitted = True

    window.quit_requested.connect(_on_quit)
    try:
        window.show()
        assert window.minimize_to_tray() is True
        assert window.isVisible() is False

        window.restore_from_tray()
        assert window.isVisible() is True

        window.force_quit()
        assert quit_emitted is True
        assert window._force_closing is True
    finally:
        stopped = bridge.stop(timeout_seconds=10.0)
        assert stopped is True

    # Verify Win32 single-instance mutex acquire -> block -> release in launch_aura.pyw
    if sys.platform == "win32":
        launcher_path = REPO_ROOT / "launch_aura.pyw"
        assert launcher_path.is_file()
        spec = importlib.util.spec_from_file_location("aura_launcher_s15", launcher_path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        orig_name = mod.MUTEX_NAME
        mod.MUTEX_NAME = f"Local\\AuraAI_S15_TestMutex_{os.getpid()}"
        h1 = mod._acquire_single_instance_mutex()
        try:
            assert h1 not in (None, 0)
            h2 = mod._acquire_single_instance_mutex()
            assert h2 is None
        finally:
            mod._release_mutex(h1)
            mod.MUTEX_NAME = orig_name
