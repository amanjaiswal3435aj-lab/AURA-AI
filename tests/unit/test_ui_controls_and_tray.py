"""Headless PySide6 tests for ApprovalDialog, SettingsPage, Notifications, and SystemTray."""

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from pydantic import Field
from PySide6.QtWidgets import QApplication

from aura.agent import AgentExecutionResult, AgentTaskStatus
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools import (
    FunctionTool,
    StrictToolModel,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.ui import (
    AsyncBackendBridge,
    MainWindow,
    SystemTrayController,
    ThemeMode,
    create_default_aura_icon,
)


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def _pump_until(
    qt_app: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout_seconds: float = 5.0,
) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qt_app.processEvents()
    return predicate()


class _WriteNoteInput(StrictToolModel):
    query: str = Field(default="memo", min_length=1)


class _WriteNoteOutput(StrictToolModel):
    written: str


def test_approval_dialog_approves_and_denies_write_tool_through_main_window(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_use_llm_synthesis=False,
    )
    app = Application(settings, logging.getLogger("test.aura.ui.approval"))

    async def write_note(params: _WriteNoteInput) -> _WriteNoteOutput:
        return _WriteNoteOutput(written=params.query)

    app.tool_registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="write_local_memo",
                description="Write a local memo requiring user approval.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
            ),
            input_model=_WriteNoteInput,
            output_model=_WriteNoteOutput,
            handler=write_note,
        )
    )

    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    results: list[AgentExecutionResult] = []
    window.agent_run_finished.connect(results.append)

    try:
        init_handle = window.initialize_state()
        assert _pump_until(qt_app, lambda: init_handle.is_done)

        # 1. Approve via modeless ApprovalDialog.
        window.send_agent_task("Run write_local_memo for project kickoff")
        assert _pump_until(qt_app, lambda: window.active_approval_dialog is not None)
        dialog = window.active_approval_dialog
        assert dialog is not None
        assert dialog.request.tool_name == "write_local_memo"
        dialog.approve_request()

        assert _pump_until(qt_app, lambda: len(results) == 1)
        assert results[0].status is AgentTaskStatus.COMPLETED

        # 2. Deny via ApprovalDialog -> Agent reports APPROVAL_REQUIRED honestly.
        window.send_agent_task("Run write_local_memo for second draft")
        assert _pump_until(qt_app, lambda: window.active_approval_dialog is not None)
        dialog2 = window.active_approval_dialog
        assert dialog2 is not None
        dialog2.deny_request()

        assert _pump_until(qt_app, lambda: len(results) == 2)
        assert results[1].status is AgentTaskStatus.APPROVAL_REQUIRED
    finally:
        window.force_quit()
        bridge.stop()


def test_settings_page_notifications_and_tray_controller(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )
    app = Application(settings, logging.getLogger("test.aura.ui.settings"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)

    try:
        init_handle = window.initialize_state()
        assert _pump_until(qt_app, lambda: init_handle.is_done)

        # Apply light theme and Agent default mode from SettingsPage.
        window.select_page("settings")
        window.settings_page._theme_combo.setCurrentIndex(1)
        window.settings_page._mode_combo.setCurrentIndex(1)
        window.settings_page.apply_preferences()

        assert window.theme_manager.mode is ThemeMode.LIGHT
        assert window.chat_workspace.current_mode == "agent"
        assert len(window.notification_manager.history) >= 1
        assert "Preferences Saved" in window.notification_manager.history[-1].title

        # Disabling notifications suppresses further banner recording.
        prev_count = len(window.notification_manager.history)
        window.settings_page._notifications_checkbox.setChecked(False)
        window.settings_page.apply_preferences()
        window.notification_manager.notify("Muted", "Should not record")
        assert len(window.notification_manager.history) == prev_count

        # SystemTrayController exposes expected menu actions and icon cleanly offscreen.
        icon = create_default_aura_icon()
        assert not icon.isNull()
        tray = SystemTrayController()
        assert set(tray.action_names) == {"restore", "new_chat", "toggle_theme", "quit"}

        quit_called = False

        def on_quit() -> None:
            nonlocal quit_called
            quit_called = True

        tray.quit_requested.connect(on_quit)
        assert tray.trigger_action("quit") is True
        assert quit_called is True
    finally:
        window.force_quit()
        bridge.stop()
