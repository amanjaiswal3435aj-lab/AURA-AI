"""Headless PySide6 unit tests for ThemeManager, AsyncBackendBridge, and ApprovalBridge."""

import asyncio
import logging
import os
import time
from collections.abc import Callable
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from pydantic import Field
from PySide6.QtWidgets import QApplication, QWidget

from aura.agent import ApprovalRequest
from aura.core.application import Application
from aura.core.config import Settings
from aura.core.lifecycle import LifecycleState
from aura.tools import (
    FunctionTool,
    StrictToolModel,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.ui import (
    AsyncBackendBridge,
    DesktopApprovalBridge,
    ThemeManager,
    ThemeMode,
    build_stylesheet,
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


def _make_application(tmp_path: Path) -> Application:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    return Application(settings, logging.getLogger("test.aura.ui.foundation"))


def test_theme_manager_compiles_and_toggles_dark_and_light_stylesheets(
    qt_app: QApplication,
) -> None:
    widget = QWidget()
    manager = ThemeManager(initial_mode=ThemeMode.DARK)
    observed: list[str] = []
    manager.theme_changed.connect(observed.append)

    manager.set_theme(ThemeMode.DARK, target=widget)
    assert manager.mode is ThemeMode.DARK
    assert "#11151C" in widget.styleSheet()

    toggled = manager.toggle(target=widget)
    assert toggled is ThemeMode.LIGHT
    assert "#F5F7FB" in widget.styleSheet()
    assert observed == ["dark", "light"]
    assert build_stylesheet(ThemeMode.DARK) != build_stylesheet(ThemeMode.LIGHT)
    widget.deleteLater()
    qt_app.processEvents()


def test_async_backend_bridge_runs_application_and_delivers_progress_without_blocking(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    app = _make_application(tmp_path)
    bridge = AsyncBackendBridge(app)
    bridge.start()

    try:
        assert bridge.is_running is True
        assert app.state is LifecycleState.RUNNING

        progress_items: list[str] = []
        results: list[object] = []
        done_flag = False

        def on_done() -> None:
            nonlocal done_flag
            done_flag = True

        async def _create_and_stream(emit) -> str:
            conv = await app.conversation_engine.create_conversation(title="GUI Thread Test")
            emit("step-1")
            await asyncio.sleep(0.02)
            emit("step-2")
            return str(conv.conversation_id)

        handle = bridge.submit(
            _create_and_stream,
            on_progress=progress_items.append,
            on_succeeded=results.append,
            on_finished=on_done,
        )

        assert _pump_until(qt_app, lambda: done_flag)
        assert progress_items == ["step-1", "step-2"]
        assert len(results) == 1
        assert handle.is_done is True
    finally:
        bridge.stop()

    assert bridge.is_running is False
    assert app.state is LifecycleState.STOPPED


def test_async_backend_bridge_cancels_long_running_task_cleanly(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    app = _make_application(tmp_path)
    bridge = AsyncBackendBridge(app)
    bridge.start()

    try:
        started_flag = False
        cancelled_flag = False

        def on_progress(val: object) -> None:
            nonlocal started_flag
            if val == "started":
                started_flag = True

        def on_cancelled() -> None:
            nonlocal cancelled_flag
            cancelled_flag = True

        async def _long_work(emit) -> str:
            emit("started")
            await asyncio.sleep(30.0)
            return "never"

        handle = bridge.submit(
            _long_work,
            on_progress=on_progress,
            on_cancelled=on_cancelled,
        )

        assert _pump_until(qt_app, lambda: started_flag)
        assert handle.cancel() is True
        assert _pump_until(qt_app, lambda: cancelled_flag)
    finally:
        bridge.stop()


class _WriteInput(StrictToolModel):
    note: str = Field(min_length=1)


class _WriteOutput(StrictToolModel):
    saved: bool


def test_desktop_approval_bridge_approves_and_times_out_safely(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    app = _make_application(tmp_path)

    async def write_handler(params: _WriteInput) -> _WriteOutput:
        return _WriteOutput(saved=bool(params.note))

    app.tool_registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="write_scratchpad",
                description="Write a note requiring explicit user approval.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
            ),
            input_model=_WriteInput,
            output_model=_WriteOutput,
            handler=write_handler,
        )
    )

    bridge = AsyncBackendBridge(app)
    approval_bridge = DesktopApprovalBridge(timeout_seconds=5.0)
    seen_requests: list[ApprovalRequest] = []

    def _approve_on_gui_thread(req: ApprovalRequest) -> None:
        seen_requests.append(req)
        approval_bridge.resolve(req.request_id, approved=True, note="Approved in test")

    approval_bridge.approval_requested.connect(_approve_on_gui_thread)
    bridge.start()

    try:
        outcomes: list[object] = []

        async def _invoke(_emit) -> object:
            return await app.tool_executor.execute(
                ToolInvocationRequest(
                    tool_name="write_scratchpad",
                    arguments={"note": "GUI approval works"},
                ),
                approval_handler=approval_bridge,
            )

        bridge.submit(_invoke, on_succeeded=outcomes.append)

        assert _pump_until(qt_app, lambda: len(outcomes) == 1)
        assert len(seen_requests) == 1
        result = outcomes[0]
        assert result.status is ToolExecutionStatus.SUCCEEDED  # type: ignore[attr-defined]
        assert result.output == {"saved": True}  # type: ignore[attr-defined]

        # Timeout auto-denies cleanly when no GUI response arrives.
        short_bridge = DesktopApprovalBridge(timeout_seconds=0.06)
        denied_outcomes: list[object] = []

        async def _invoke_timeout(_emit) -> object:
            return await app.tool_executor.execute(
                ToolInvocationRequest(
                    tool_name="write_scratchpad",
                    arguments={"note": "Will time out"},
                ),
                approval_handler=short_bridge,
            )

        bridge.submit(_invoke_timeout, on_succeeded=denied_outcomes.append)

        assert _pump_until(qt_app, lambda: len(denied_outcomes) == 1)
        result2 = denied_outcomes[0]
        assert result2.status is ToolExecutionStatus.APPROVAL_REQUIRED  # type: ignore[attr-defined]
        short_bridge.close()
    finally:
        approval_bridge.close()
        bridge.stop()
