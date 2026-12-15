"""Unit tests for Slice 3: Slash Commands and Prompt Templates."""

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
from aura.ui.widgets.chat_workspace import ChatWorkspace
from aura.ui.widgets.slash_commands import (
    PromptTemplateStore,
    extract_template_variables,
    parse_slash_arguments,
)


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_parse_arguments_and_template_expansion(tmp_path: Path) -> None:
    store = PromptTemplateStore(tmp_path / "prompt_templates.json")

    params, rest = parse_slash_arguments('lang=Rust style="bullet list" build a parser')
    assert params == {"lang": "Rust", "style": "bullet list"}
    assert rest == "build a parser"

    expanded, tpl = store.expand_message("/code lang=Rust write binary search")
    assert tpl is not None
    assert tpl.command == "code"
    assert "Rust" in expanded
    assert "write binary search" in expanded

    unknown, none_tpl = store.expand_message("/not_a_real_command keep raw")
    assert none_tpl is None
    assert unknown == "/not_a_real_command keep raw"


def test_custom_template_persistence_and_delete_protection(tmp_path: Path) -> None:
    storage = tmp_path / "prompt_templates.json"
    store = PromptTemplateStore(storage)

    created = store.save_custom(
        command="review",
        title="PR Code Review",
        description="Review code for bugs and security",
        template="Review this {lang} diff:\n{input}",
        default_params={"lang": "Python"},
        preferred_mode="agent",
    )
    assert created.command == "review"
    assert extract_template_variables(created.template) == ["lang", "input"]
    assert storage.exists()

    reloaded = PromptTemplateStore(storage)
    loaded = reloaded.get("review")
    assert loaded is not None
    assert loaded.preferred_mode == "agent"

    # Built-in commands cannot be deleted; custom ones can
    assert reloaded.delete_custom("summarize") is False
    assert reloaded.delete_custom("review") is True
    assert reloaded.get("review") is None


def test_chat_workspace_slash_tray_completion_and_send_expansion(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    workspace = ChatWorkspace()
    workspace.set_prompt_template_store(PromptTemplateStore(tmp_path / "templates.json"))

    sent_payloads: list[tuple[str, str]] = []
    workspace.send_requested.connect(lambda text, mode, _paths: sent_payloads.append((text, mode)))

    workspace.set_input_text("/res")
    assert workspace.slash_tray.isHidden() is False
    assert "research" in workspace.slash_tray.visible_commands()

    # Tab selects /research and switches mode to agent
    tab_event = QKeyEvent(
        QKeyEvent.Type.KeyPress,
        Qt.Key.Key_Tab,
        Qt.KeyboardModifier.NoModifier,
    )
    workspace.eventFilter(workspace._input, tab_event)
    assert workspace.slash_tray.isHidden() is True
    assert workspace._input.toPlainText() == "/research "
    assert workspace.current_mode == "agent"

    workspace.set_input_text("/research depth=brief local LLM benchmarks")
    workspace._on_send_clicked()

    assert len(sent_payloads) == 1
    sent_text, sent_mode = sent_payloads[0]
    assert sent_mode == "agent"
    assert "depth level 'brief'" in sent_text
    assert "local LLM benchmarks" in sent_text


def test_prompt_template_library_dialog_save_and_insert(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    workspace = ChatWorkspace()
    workspace.set_prompt_template_store(PromptTemplateStore(tmp_path / "templates.json"))

    dialog = workspace.build_prompt_template_library()
    dialog._clear_editor_for_new()
    dialog._cmd_edit.setText("standup")
    dialog._title_edit.setText("Daily Standup")
    dialog._desc_edit.setText("Format yesterday/today/blockers")
    dialog._body_edit.setPlainText("Turn these notes into a standup update:\n{input}")
    dialog._args_edit.setText("Finished Slice 3 tests")

    saved = dialog.save_current_template()
    assert saved is not None
    assert saved.command == "standup"

    inserted = dialog.insert_expanded_prompt()
    assert inserted is not None
    assert "Finished Slice 3 tests" in workspace._input.toPlainText()


def test_main_window_exposes_prompt_templates_in_command_palette(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.ui.slash"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    try:
        palette = window.build_command_palette()
        ids = {entry.entry_id for entry in palette.visible_entries()}
        assert "action:prompt_templates" in ids
        assert window.chat_workspace.prompt_template_store.storage_path == (
            tmp_path / "prompt_templates.json"
        )
    finally:
        window.close()
        bridge.stop()
