"""Stage 2A (BUG-001 & UI-001) tests for WorkflowView MainWindow wiring and mode toggle."""

from __future__ import annotations

import logging
import time
from pathlib import Path

from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.ui import AsyncBackendBridge, MainWindow
from aura.ui.theme import ThemeMode, build_stylesheet
from aura.ui.widgets.chat_workspace import ChatWorkspace
from aura.ui.widgets.workflow_view import WorkflowView
from aura.workflows import WorkflowRunStatus


def _qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_ui001_theme_styles_combobox_popup_and_chat_mode_buttons_toggle() -> None:
    _qapp()
    for mode in (ThemeMode.DARK, ThemeMode.LIGHT):
        qss = build_stylesheet(mode)
        assert "QComboBox::drop-down" in qss
        assert "QComboBox QAbstractItemView" in qss
        assert 'QPushButton[role="mode_toggle"]:checked' in qss

    cw = ChatWorkspace()
    try:
        assert cw.current_mode == "chat"
        assert cw._chat_mode_btn.isChecked() is True
        assert cw._agent_mode_btn.isChecked() is False

        cw._agent_mode_btn.click()
        assert cw.current_mode == "agent"
        assert cw._agent_mode_btn.isChecked() is True
        assert cw._chat_mode_btn.isChecked() is False

        cw.set_busy(True)
        assert cw._chat_mode_btn.isEnabled() is False
        assert cw._agent_mode_btn.isEnabled() is False
        assert cw._mode_combo.isEnabled() is False

        cw.set_busy(False)
        assert cw._chat_mode_btn.isEnabled() is True
        assert cw._agent_mode_btn.isEnabled() is True

        cw.set_mode("chat")
        assert cw.current_mode == "chat"
        assert cw._chat_mode_btn.isChecked() is True
    finally:
        cw.deleteLater()


def test_bug001_main_window_wires_workflow_view_end_to_end(tmp_path: Path) -> None:
    app_qt = _qapp()
    approved = tmp_path / "workspace"
    approved.mkdir()
    (approved / "README.md").write_text("# Sample Project\n", encoding="utf-8")

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.s2a.bug001"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    try:
        window.approval_bridge.approval_requested.disconnect()
        window.approval_bridge.approval_requested.connect(
            lambda req_id, _req: window.approval_bridge.resolve(
                req_id,
                approved=True,
                note="Auto-approved in S2A test",
            )
        )

        def _wait_until(predicate, timeout_s: float = 8.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                app_qt.processEvents()
                if predicate():
                    return
                time.sleep(0.02)
            raise AssertionError("Timed out waiting for WorkflowView MainWindow update.")

        _wait_until(lambda: bridge.is_running)
        assert "workflows" in window._page_keys
        assert isinstance(window.workflow_view, WorkflowView)

        window.select_page("workflows")
        window.workflow_view._template_combo.setCurrentText("workspace_audit")
        window.workflow_view._prompt_input.setText("README.md")
        window.workflow_view._plan_button.click()

        assert window.workflow_view.current_definition is not None
        assert window.workflow_view._approve_run_button.isEnabled() is True

        window.workflow_view._approve_run_button.click()
        _wait_until(
            lambda: (
                window.workflow_view.last_result is not None
                and window.workflow_view.last_result.status is WorkflowRunStatus.COMPLETED
            )
        )
        assert window.workflow_view.progress_value == 100
        assert window.workflow_view._runs_list.count() >= 1
        assert window.workflow_view._cancel_button.isEnabled() is False
    finally:
        window.close()
        window.deleteLater()
        app_qt.processEvents()
        bridge.stop()


def test_ui002_workflow_view_public_setters_and_main_window_controller_decoupling() -> None:
    import re

    _qapp()
    view = WorkflowView()
    try:
        view.set_summary("Ready to plan")
        view.set_run_state("Status: running...", cancel_enabled=True)
        assert view._summary_label.text() == "Ready to plan"
        assert view._run_status_label.text() == "Status: running..."
        assert view._cancel_button.isEnabled() is True
        view.set_run_state(cancel_enabled=False)
        assert view._cancel_button.isEnabled() is False
    finally:
        view.deleteLater()

    repo_root = Path(__file__).resolve().parents[2]
    for rel in ("src/aura/ui/main_window.py", "src/aura/ui/controllers.py"):
        src = (repo_root / rel).read_text(encoding="utf-8")
        assert not re.findall(r"self\._\w+\._\w+", src), f"Private child access in {rel}"
        assert "app._settings" not in src
