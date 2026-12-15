"""Unit tests for the Ctrl+K Command Palette widget and MainWindow integration."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.ui import AsyncBackendBridge, MainWindow
from aura.ui.widgets.command_palette import CommandEntry, CommandPaletteDialog, fuzzy_score


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_fuzzy_score_ranks_prefix_and_subsequence() -> None:
    exact = fuzzy_score("settings", "Settings")
    prefix = fuzzy_score("set", "Settings")
    subseq = fuzzy_score("stg", "Settings")
    miss = fuzzy_score("xyz", "Settings")

    assert exact is not None and prefix is not None and subseq is not None
    assert exact > prefix > subseq > 0
    assert miss is None


def test_command_palette_filters_navigates_and_executes(qt_app: QApplication) -> None:
    ran: list[str] = []
    entries = [
        CommandEntry("1", "New Conversation", "Action", lambda: ran.append("new")),
        CommandEntry("2", "Toggle Light / Dark Theme", "Action", lambda: ran.append("theme")),
        CommandEntry("3", "Go to Settings", "Page", lambda: ran.append("settings")),
    ]
    dialog = CommandPaletteDialog(entries)

    assert len(dialog.visible_entries()) == 3

    dialog.search_input.setText("thm")
    visible = dialog.visible_entries()
    assert len(visible) == 1
    assert visible[0].entry_id == "2"

    dialog.search_input.setText("")
    down_event = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
    dialog.eventFilter(dialog.search_input, down_event)
    assert dialog.results_list.currentRow() == 1

    assert dialog.execute_selected() is True
    assert ran == ["theme"]
    assert dialog.last_executed is not None
    assert dialog.last_executed.entry_id == "2"


def test_main_window_command_palette_lists_actions_and_switches_pages(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.ui.palette"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    try:
        palette = window.build_command_palette()
        ids = {entry.entry_id for entry in palette.visible_entries()}
        assert "action:new_chat" in ids
        assert "action:toggle_theme" in ids

        palette.search_input.setText("settings")
        visible = palette.visible_entries()
        assert any(entry.entry_id == "page:settings" for entry in visible)
        assert palette.execute_selected() is True
    finally:
        window.close()
        bridge.stop()
