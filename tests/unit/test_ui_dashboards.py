"""Headless PySide6 tests for Task Progress, Tool History, Memory, and Automation views."""

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from aura.agent import AgentTaskStatus
from aura.ai.contracts import MessageRole
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools import ToolExecutionStatus
from aura.ui import AsyncBackendBridge, MainWindow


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


def test_dashboards_populate_from_agent_runs_audit_history_and_conversation_memory(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    notes_dir = tmp_path / "approved_notes"
    notes_dir.mkdir()
    doc = notes_dir / "python_tips.md"
    doc.write_text("Use pathlib for cross-platform paths.", encoding="utf-8")

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(notes_dir,),
        agent_use_llm_synthesis=False,
    )
    app = Application(settings, logging.getLogger("test.aura.ui.dashboards"))
    bridge = AsyncBackendBridge(app)
    bridge.start()

    window = MainWindow(bridge)
    try:
        # Seed one conversation with a summary checkpoint for the Memory dashboard.
        async def _seed(_emit) -> None:
            conv = await app.conversation_repository.create_conversation(
                title="Python Memory Thread"
            )
            await app.conversation_repository.append_message(
                conv.conversation_id,
                MessageRole.USER,
                "Remember AVL tree rotations.",
            )
            await app.conversation_repository.update_summary(
                conv.conversation_id,
                summary="Discussed AVL tree rotations.",
                through_sequence=1,
            )

        seed_handle = bridge.submit(_seed)
        assert _pump_until(qt_app, lambda: seed_handle.is_done)

        init_handle = window.initialize_state()
        assert _pump_until(qt_app, lambda: init_handle.is_done)

        # Automation dashboard reflects all 51 registered tools and approved directory.
        assert window.automation_dashboard.tool_row_count == 161
        assert window.automation_dashboard.approved_directory_count == 1
        # Automation dashboard reflects all 51 registered tools and approved directory.
        assert window.automation_dashboard.tool_row_count == 161
        assert window.automation_dashboard.approved_directory_count == 1

        # Memory dashboard shows seeded conversation and supports live search.
        assert window.memory_dashboard.summary_row_count == 1
        search_handle = window.search_memory_dashboard("AVL tree")
        assert _pump_until(qt_app, lambda: search_handle.is_done)
        assert window.memory_dashboard.search_hit_count == 1

        # Launch controlled agent task from Automation dashboard -> updates Task Progress & History.
        window.automation_dashboard._task_input.setText(
            "Find my Python notes and summarize the important concepts."
        )
        window.automation_dashboard._emit_launch()

        assert _pump_until(
            qt_app,
            lambda: window.task_progress_view.last_result is not None,
        )
        result = window.task_progress_view.last_result
        assert result is not None
        assert result.status is AgentTaskStatus.COMPLETED
        assert window.task_progress_view.progress_value == 100
        assert window.task_progress_view.step_row_count == 3

        # Tool History view automatically refreshes with SQLite AuditRecords.
        assert _pump_until(qt_app, lambda: window.tool_history_view.record_count == 2)

        # Filtering by DENIED returns 0 records cleanly.
        filter_handle = window.refresh_tool_history(status=ToolExecutionStatus.DENIED)
        assert _pump_until(qt_app, lambda: filter_handle.is_done)
        assert window.tool_history_view.record_count == 0
    finally:
        window.close()
        bridge.stop()
