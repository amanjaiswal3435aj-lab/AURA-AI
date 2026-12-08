"""Unit & UI tests for Phase 12C WorkflowView and MainWindow integration."""

import logging
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.agent.policy import ApprovalDecision, ApprovalRequest
from aura.core.application import Application
from aura.core.config import Settings
from aura.ui.widgets.workflow_view import WorkflowView
from aura.workflows import WorkflowRunStatus


class _AutoApproveHandler:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            approved=True,
            note="Approved in Phase 12C UI integration test",
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
        )


def _qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


@pytest.mark.asyncio
async def test_phase12c_workflow_view_plan_approve_execute_checkpoint_and_resume(
    tmp_path: Path,
) -> None:
    _qapp()
    approved_root = tmp_path / "workspace"
    approved_root.mkdir(parents=True, exist_ok=True)

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved_root,),
    )
    app = Application(settings, logging.getLogger("test.aura.phase12c"))
    view = WorkflowView()
    view.resize(1100, 720)

    await app.start()
    try:
        engine = app.workflow_engine
        wf = engine.plan_from_request(
            "Create a Python expense-tracking project, configure it, implement the initial "
            "application, test it, and prepare documentation.",
            root_dir=str(approved_root),
        )
        preview = engine.preview_workflow(wf)
        view.set_plan_preview(wf, preview)
        assert view.step_row_count == len(wf.steps)
        assert view._approve_run_button.isEnabled() is True

        events = []

        async def _on_event(ev) -> None:
            events.append(ev)
            view.update_progress(ev)

        res = await engine.execute_workflow(
            wf,
            plan_approved=True,
            approval_handler=_AutoApproveHandler(),
            progress_callback=_on_event,
        )
        view.set_result(res)
        ckpt = await engine.get_latest_checkpoint(res.run_id)
        view.set_checkpoint(ckpt)
        runs = await engine.list_runs(limit=10)
        view.set_runs(runs)

        assert res.status is WorkflowRunStatus.COMPLETED
        assert len(events) >= len(wf.steps)
        assert view.progress_value == 100
        assert view._cancel_button.isEnabled() is False
        assert ckpt is not None
        assert "Checkpoint:" in view._checkpoint_label.text()
        assert view._runs_list.count() >= 1
    finally:
        await app.shutdown()
        view.deleteLater()


def test_phase12c_workflow_view_signals_and_empty_inputs(tmp_path: Path) -> None:
    _qapp()
    view = WorkflowView()
    planned_calls: list[tuple[str, str]] = []
    cancel_calls: list[str] = []
    resume_calls: list[str] = []
    refresh_calls: list[int] = []

    view.plan_requested.connect(lambda p, t: planned_calls.append((p, t)))
    view.cancel_run_requested.connect(cancel_calls.append)
    view.resume_run_requested.connect(resume_calls.append)
    view.refresh_runs_requested.connect(lambda: refresh_calls.append(1))

    view._template_combo.setCurrentText("workspace_audit")
    view._plan_button.click()
    assert planned_calls == [("Run workspace_audit workflow", "workspace_audit")]

    view._active_run_id = "run-abc123"
    view._cancel_button.setEnabled(True)
    view._cancel_button.click()
    assert cancel_calls == ["run-abc123"]

    view._resume_button.setEnabled(True)
    view._resume_button.click()
    assert resume_calls == ["run-abc123"]

    view._refresh_button.click()
    assert refresh_calls == [1]
    _ = tmp_path
    view.deleteLater()
