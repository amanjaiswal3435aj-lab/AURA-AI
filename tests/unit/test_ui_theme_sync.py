"""Unit tests verifying Dark and Light theme synchronization across AURA UI widgets."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.ui import AsyncBackendBridge, MainWindow
from aura.ui.theme_palette import build_unified_qss, get_palette, status_badge_colors
from aura.ui.widgets.chat_workspace import ChatWorkspace
from aura.ui.widgets.command_palette import CommandEntry, CommandPaletteDialog


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_theme_palette_tokens_and_qss_differ_cleanly() -> None:
    dark = get_palette(True)
    light = get_palette(False)

    assert dark.window_bg != light.window_bg
    assert dark.text_primary != light.text_primary
    assert dark.window_bg in build_unified_qss(True)
    assert light.window_bg in build_unified_qss(False)
    assert status_badge_colors("SUCCESS", is_dark=True) != status_badge_colors(
        "SUCCESS",
        is_dark=False,
    )


def test_workspace_and_command_palette_switch_dark_and_light(qt_app: QApplication) -> None:
    workspace = ChatWorkspace()
    workspace.append_message("You", "Theme check")
    workspace.append_message(
        "AURA",
        "<think>Checking contrast</think>\n`inline` **bold**\n```python\nprint(1)\n```",
    )
    workspace.add_tool_card("TestTool", status="SUCCESS", latency_ms=12.0)

    workspace.apply_theme(True)
    assert workspace.rich_transcript.is_dark is True
    assert get_palette(True).surface_bg in workspace.rich_transcript._container.styleSheet()

    workspace.apply_theme(False)
    assert workspace.rich_transcript.is_dark is False
    assert get_palette(False).surface_bg in workspace.rich_transcript._container.styleSheet()

    dialog = CommandPaletteDialog(
        [CommandEntry("1", "Toggle Theme", "Action", lambda: None)],
        is_dark=True,
    )
    assert get_palette(True).panel_bg in dialog.styleSheet()


def test_main_window_toggles_dark_and_light_in_sync(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.ui.theme"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    try:
        before = window._is_dark_theme_active()
        window._on_toggle_theme()
        after = window._is_dark_theme_active()

        assert after != before
        assert window.chat_workspace.rich_transcript.is_dark is after
        assert get_palette(after).window_bg in window.styleSheet()
    finally:
        window.close()
        bridge.stop()
