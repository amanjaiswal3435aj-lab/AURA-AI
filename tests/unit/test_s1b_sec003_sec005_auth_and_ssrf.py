"""Stage 1B (SEC-003 & SEC-005) regression tests for tool approval schemas and URL allowlists."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aura.agent.policy import ApprovalDecision, ApprovalRequest
from aura.core.application import Application
from aura.core.config import Settings
from aura.integrations import (
    ExternalIntegrationManager,
    IntegrationActionKind,
    IntegrationConfig,
    IntegrationProviderId,
    IntegrationScopePolicy,
    validate_official_endpoint,
)
from aura.tools.contracts import ToolExecutionStatus, ToolInvocationRequest


class _ApproveAllHandler:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            approved=True,
            decided_by="security_test_user",
            note="Explicitly approved in S1B test.",
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
        )


@pytest.mark.asyncio
async def test_sec003_no_registered_tool_exposes_llm_approval_or_auth_flags(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
    )
    app = Application(settings, logging.getLogger("test.aura.s1b.sec003.schemas"))
    await app.start()
    try:
        forbidden_fields = {"approved", "authorized", "is_approved", "auto_approve"}
        violations: list[tuple[str, set[str]]] = []
        for spec in app.tool_registry.list_specs():
            props = set(spec.input_schema.get("properties", {}).keys())
            overlap = props & forbidden_fields
            if overlap:
                violations.append((spec.name, overlap))
        assert violations == []
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_sec003_integration_proactive_and_multimodal_reject_caller_approved_flag(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
    )
    app = Application(settings, logging.getLogger("test.aura.s1b.sec003.reject"))
    await app.start()
    try:
        future_iso = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        bad_invocations = (
            (
                "integration_send_email",
                {
                    "provider": "gmail",
                    "recipient_or_draft_id": "a@example.com",
                    "body_text": "hi",
                    "approved": True,
                },
            ),
            (
                "integration_create_calendar_event",
                {
                    "provider": "google_calendar",
                    "calendar_id": "primary",
                    "summary": "Sync",
                    "approved": True,
                },
            ),
            (
                "integration_create_drive_file",
                {"file_name": "notes.txt", "approved": True},
            ),
            (
                "integration_create_github_issue",
                {"repo": "owner/repo", "title": "Bug", "approved": True},
            ),
            (
                "multimodal_approve_fix_action",
                {"action_id": "fix-1", "approved": True},
            ),
            (
                "proactive_schedule_task",
                {
                    "title": "Hidden write task",
                    "task_kind": "one_time_reminder",
                    "schedule_kind": "once",
                    "run_at": future_iso,
                    "permission_scope": "local_write",
                    "approved": True,
                },
            ),
        )
        for tool_name, arguments in bad_invocations:
            res = await app.tool_executor.execute(
                ToolInvocationRequest(tool_name=tool_name, arguments=arguments),
                approval_handler=_ApproveAllHandler(),
            )
            assert res.status is not ToolExecutionStatus.SUCCEEDED
            assert res.output is None
            assert res.error is not None
            assert "approved" in res.error

        # Scheduling a write-scoped proactive task via ToolExecutor never pre-approves execution
        sched_res = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="proactive_schedule_task",
                arguments={
                    "title": "Write-scoped scheduled task",
                    "task_kind": "one_time_reminder",
                    "schedule_kind": "once",
                    "run_at": future_iso,
                    "permission_scope": "local_write",
                },
            ),
            approval_handler=_ApproveAllHandler(),
        )
        assert sched_res.status is ToolExecutionStatus.SUCCEEDED
        assert sched_res.output is not None
        task_data = sched_res.output["data"]["task"]
        assert task_data["requires_approval"] is True
        assert task_data["approved"] is False

        # Direct bypass of proactive_manage_task(operation="approve_task") fails closed
        manage_tool = app.tool_registry.get("proactive_manage_task")
        direct_approve = await manage_tool.execute(
            manage_tool.input_model(operation="approve_task", task_id=task_data["task_id"])
        )
        assert direct_approve.allowed is False
        assert direct_approve.status == "approval_required"
    finally:
        await app.shutdown()


def test_sec005_validate_official_endpoint_blocks_lookalike_hosts_ports_and_traversal() -> None:
    mgr = ExternalIntegrationManager(config=IntegrationConfig(bind_default_adapters=False))
    outlook_policy = mgr.get_policy(IntegrationProviderId.MICROSOFT_OUTLOOK)
    github_policy = mgr.get_policy(IntegrationProviderId.GITHUB)
    gmail_policy = mgr.get_policy(IntegrationProviderId.GMAIL)

    assert (
        validate_official_endpoint(
            "https://graph.microsoft.com/v1.0/me/messages",
            outlook_policy,
        )
        == "https://graph.microsoft.com/v1.0/me/messages"
    )
    assert (
        validate_official_endpoint(
            "https://graph.microsoft.com/v1.0/me/messages/msg-1/send",
            outlook_policy,
        )
        == "https://graph.microsoft.com/v1.0/me/messages/msg-1/send"
    )
    assert (
        validate_official_endpoint(
            "https://api.github.com/repos/aman/aura/issues",
            github_policy,
        )
        == "https://api.github.com/repos/aman/aura/issues"
    )

    with pytest.raises(ValueError):
        validate_official_endpoint(
            "https://graph.microsoft.com/v1.0/me/messages_evil",
            outlook_policy,
        )

    bare_host_policy = IntegrationScopePolicy(
        provider_id=IntegrationProviderId.GITHUB,
        display_name="GitHub Bare",
        supported_actions=(IntegrationActionKind.READ,),
        endpoint_allowlist=("https://api.github.com",),
    )
    assert (
        validate_official_endpoint("https://api.github.com/repos/a/b", bare_host_policy)
        == "https://api.github.com/repos/a/b"
    )
    with pytest.raises(ValueError):
        validate_official_endpoint("https://api.github.com.evil.com/repos/a/b", bare_host_policy)

    adversarial = (
        "https://gmail.googleapis.com/gmail/v1/../../admin",
        "https://gmail.googleapis.com/gmail/v1/%2e%2e/admin",
        "https://gmail.googleapis.com/gmail/v1/users%2f..%2fadmin",
        "https://gmail.googleapis.com/gmail/v1/users\\me",
        "https://gmail.googleapis.com:8443/gmail/v1/users/me/messages",
        "https://gmail.googleapis.com/gmail/v1/users/me/messages\n",
        "http://gmail.googleapis.com/gmail/v1/users/me/messages",
        "https://user:pass@gmail.googleapis.com/gmail/v1/users/me/messages",
    )
    for bad_url in adversarial:
        with pytest.raises(ValueError):
            validate_official_endpoint(bad_url, gmail_policy)
