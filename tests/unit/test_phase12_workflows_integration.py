"""Integration tests for Phase 12B Settings and Application workflow_engine wiring."""

import logging
from pathlib import Path

import pytest

from aura.core.application import Application
from aura.core.config import Settings
from aura.workflows import WorkflowConfig, WorkflowEngine


def test_phase12b_settings_workflow_config_defaults_and_overrides(tmp_path: Path) -> None:
    defaults = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    wf_cfg = defaults.to_workflow_config()
    assert isinstance(wf_cfg, WorkflowConfig)
    assert wf_cfg.max_steps_per_workflow == 30
    assert wf_cfg.max_retries_per_step == 3
    assert wf_cfg.require_plan_approval_for_writes is True
    assert wf_cfg.large_change_step_threshold == 2
    assert wf_cfg.max_checkpoints_per_run == 100

    custom = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        workflow_max_steps_per_workflow=12,
        workflow_max_retries_per_step=1,
        workflow_require_plan_approval_for_writes=False,
        workflow_large_change_step_threshold=4,
        workflow_max_checkpoints_per_run=40,
    )
    custom_cfg = custom.to_workflow_config()
    assert custom_cfg.max_steps_per_workflow == 12
    assert custom_cfg.max_retries_per_step == 1
    assert custom_cfg.require_plan_approval_for_writes is False
    assert custom_cfg.large_change_step_threshold == 4
    assert custom_cfg.max_checkpoints_per_run == 40


@pytest.mark.asyncio
async def test_phase12b_application_wires_and_starts_workflow_engine(tmp_path: Path) -> None:
    approved = tmp_path / "approved"
    approved.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.phase12b"))
    assert isinstance(app.workflow_engine, WorkflowEngine)
    assert app.workflow_engine.is_started is False

    await app.start()
    try:
        assert app.workflow_engine.is_started is True
        templates = app.workflow_engine.template_registry.list_templates()
        template_ids = {tid for tid, _ in templates}
        assert "python_project_scaffold" in template_ids
        assert "workspace_audit" in template_ids
    finally:
        await app.shutdown()
        assert app.workflow_engine.is_started is False
