"""Regression tests for SEC-008 workflow plan-approval bypass prevention."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from aura.core.application import Application
from aura.core.config import Settings
from aura.proactive.contracts import (
    AutomationActionKind,
    AutomationTriggerKind,
    NotificationKind,
)
from aura.tools.proactive import ManageAutomationRuleInput


def test_sec008_rejects_approved_flag_in_manage_automation_rule_input() -> None:
    with pytest.raises(ValidationError, match="approved"):
        ManageAutomationRuleInput(
            operation="create",
            name="Self Approved Rule",
            trigger_kind=AutomationTriggerKind.MANUAL,
            action_kind=AutomationActionKind.TRIGGER_WORKFLOW,
            action_config={"workflow_id": "wf-1", "approved": True},
        )


@pytest.mark.asyncio
async def test_sec008_rule_action_never_forwards_preapproved_workflow(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
    )
    app = Application(settings, logging.getLogger("test.aura.s5a.sec008"))
    await app.start()
    triggered_calls: list[tuple[str, dict, bool]] = []

    async def _fake_workflow_trigger(wf_id: str, params: dict, approved: bool) -> dict:
        triggered_calls.append((wf_id, params, approved))
        return {"status": "ok"}

    svc = app.proactive_service
    orig_trigger = svc._workflow_trigger
    svc._workflow_trigger = _fake_workflow_trigger
    try:
        now = datetime.now(UTC)
        rule = await svc.create_rule(
            name="Bypass Attempt Rule",
            trigger_kind=AutomationTriggerKind.MANUAL,
            action_kind=AutomationActionKind.TRIGGER_WORKFLOW,
            action_config={"workflow_id": "wf-secret"},
            now=now,
        )
        await svc._execute_rule_action(rule, {}, now)
        assert triggered_calls == []
        notifs = await svc.notifications.list_notifications(limit=10)
        assert any(n.kind is NotificationKind.APPROVAL_REQUIRED for n in notifs)
    finally:
        svc._workflow_trigger = orig_trigger
        await app.shutdown()
