"""Unit tests for Slice 4: Side-by-side Canvas Split-Pane Editor."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.ui import AsyncBackendBridge, MainWindow
from aura.ui.theme_palette import get_palette
from aura.ui.widgets.canvas_pane import CanvasPane
from aura.ui.widgets.chat_workspace import ChatWorkspace


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_canvas_pane_edit_preview_export_and_send_to_chat(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    pane = CanvasPane()
    staged: list[str] = []
    pane.send_to_chat_requested.connect(staged.append)

    pane.set_document("# Roadmap\n- **Slice 4** Canvas editor", language="markdown", title="Plan")
    assert pane.title == "Plan"
    assert pane.language == "markdown"
    assert pane.view_mode == "edit"

    pane.set_view_mode("preview")
    assert pane.view_mode == "preview"
    preview_html = pane.preview.toHtml()
    assert "font-weight:700" in preview_html
    assert "Slice 4" in pane.preview.toPlainText()

    out_file = tmp_path / "plan.md"
    pane.export_to_path(out_file)
    assert out_file.read_text(encoding="utf-8") == "# Roadmap\n- **Slice 4** Canvas editor"

    pane.send_to_chat()
    assert len(staged) == 1
    assert "Roadmap" in staged[0]

    pane.set_document("def fib(n):\n    return n", language="python", title="Fib")
    pane.set_view_mode("preview")
    assert "def fib(n):" in pane.preview.toPlainText()


def test_chat_workspace_opens_code_card_in_canvas_and_syncs_theme(
    qt_app: QApplication,
) -> None:
    workspace = ChatWorkspace()
    assert workspace.is_canvas_open() is False

    workspace.append_message("AURA", "Here is a snippet:\n```python\nprint('canvas')\n```")
    cards = workspace.rich_transcript.message_bubbles[0].code_cards
    assert len(cards) == 1

    # Clicking the CodeBlockCard Canvas button opens the snippet side-by-side
    cards[0].canvas_button.click()
    assert workspace.is_canvas_open() is True
    assert workspace.canvas_pane.language == "python"
    assert "print('canvas')" in workspace.canvas_pane.content

    # Send to Chat stages the snippet back into the composer
    workspace.canvas_pane.send_to_chat()
    assert "```python" in workspace._input.toPlainText()

    # Theme sync propagates to CanvasPane
    workspace.apply_theme(True)
    assert workspace.canvas_pane.is_dark() is True
    assert get_palette(True).panel_bg in workspace.canvas_pane.styleSheet()

    # Close button hides the pane again
    workspace.canvas_pane._close_btn.click()
    assert workspace.is_canvas_open() is False


def test_main_window_toggles_canvas_and_exposes_command_palette_entry(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.ui.canvas"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    try:
        palette = window.build_command_palette()
        ids = {entry.entry_id for entry in palette.visible_entries()}
        assert "action:toggle_canvas" in ids

        assert window.chat_workspace.is_canvas_open() is False
        assert window.toggle_canvas_pane() is True
        assert window.chat_workspace.is_canvas_open() is True
        assert window.toggle_canvas_pane() is False
        assert window.chat_workspace.is_canvas_open() is False
    finally:
        window.close()
        bridge.stop()
