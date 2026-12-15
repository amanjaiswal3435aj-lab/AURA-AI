"""Unit tests for Slice 6: System Tray and Alt+Space Quick-Ask Overlay."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.ui import AsyncBackendBridge, MainWindow
from aura.ui.theme_palette import get_palette
from aura.ui.widgets.system_tray import AuraSystemTrayController, QuickAskOverlay


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_quick_ask_overlay_submits_prompt_and_syncs_theme(qt_app: QApplication) -> None:
    overlay = QuickAskOverlay(is_dark=False)
    received: list[tuple[str, str]] = []
    overlay.prompt_submitted.connect(lambda text, mode: received.append((text, mode)))

    overlay.set_mode("agent")
    overlay.prompt_input.setText("Check disk usage")
    assert overlay.submit_prompt() is True
    assert received == [("Check disk usage", "agent")]
    assert overlay.prompt_input.text() == ""
    assert overlay.isHidden() is True

    overlay.apply_theme(True)
    assert overlay.is_dark() is True
    assert get_palette(True).panel_bg in overlay._card.styleSheet()

    overlay.apply_theme(False)
    assert overlay.is_dark() is False
    assert get_palette(False).panel_bg in overlay._card.styleSheet()


def test_system_tray_controller_menu_actions_emit_signals(qt_app: QApplication) -> None:
    tray = AuraSystemTrayController(enable_global_hotkey=False)
    events: list[str] = []
    tray.show_window_requested.connect(lambda: events.append("show"))
    tray.quick_ask_requested.connect(lambda: events.append("quick_ask"))
    tray.toggle_theme_requested.connect(lambda: events.append("theme"))
    tray.quit_requested.connect(lambda: events.append("quit"))

    tray.show_action.trigger()
    tray.quick_ask_action.trigger()
    tray.toggle_theme_action.trigger()
    tray.quit_action.trigger()

    assert events == ["show", "quick_ask", "theme", "quit"]
    tray.cleanup()


def test_main_window_quick_ask_tray_and_command_palette(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.ui.tray"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    try:
        palette = window.build_command_palette()
        ids = {entry.entry_id for entry in palette.visible_entries()}
        assert "action:quick_ask" in ids
        assert "action:minimize_to_tray" in ids

        assert window.toggle_quick_ask_overlay() is True
        assert window.quick_ask_overlay.isHidden() is False
        assert window.toggle_quick_ask_overlay() is False
        assert window.quick_ask_overlay.isHidden() is True

        assert window.minimize_to_tray() is True
        assert window.isHidden() is True
        window.restore_from_tray()
        assert window.isHidden() is False

        sent: list[tuple[str, str]] = []
        window.chat_workspace.send_requested.connect(
            lambda text, mode, _paths: sent.append((text, mode))
        )
        window.quick_ask_overlay.set_mode("agent")
        window.quick_ask_overlay.prompt_input.setText("Run pytest")
        assert window.quick_ask_overlay.submit_prompt() is True
        assert sent == [("Run pytest", "agent")]
        assert window.chat_workspace.current_mode == "agent"
    finally:
        window.close()
        bridge.stop()
