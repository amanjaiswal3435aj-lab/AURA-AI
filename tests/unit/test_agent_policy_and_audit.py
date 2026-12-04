"""Unit tests for PolicyEngine, ApprovalHandler, ExecutionLimits, and AuditRepository."""

from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from aura.agent import (
    ApprovalRequest,
    ApprovalStatus,
    AuditRepository,
    DenyAllApprovalHandler,
    ExecutionLimits,
    PolicyConfig,
    PolicyDecisionKind,
    PolicyEngine,
    redact_sensitive_values,
)
from aura.storage import DatabaseConfig, DatabaseManager
from aura.tools import ToolCategory, ToolExecutionStatus, ToolMetadata, ToolRiskLevel


def _tool_meta(
    name: str,
    *,
    category: ToolCategory = ToolCategory.UTILITY,
    risk: ToolRiskLevel = ToolRiskLevel.READ_ONLY,
    side_effects: bool = False,
) -> ToolMetadata:
    return ToolMetadata(
        name=name,
        description="Test tool metadata entry.",
        category=category,
        risk_level=risk,
        side_effects=side_effects,
    )


def test_execution_limits_validate_bounds() -> None:
    limits = ExecutionLimits()
    assert limits.max_steps_per_task == 10
    assert limits.max_tool_calls_per_task == 12

    with pytest.raises(ValidationError):
        ExecutionLimits(max_steps_per_task=0)
    with pytest.raises(ValidationError):
        ExecutionLimits(max_tool_calls_per_task=500)


def test_policy_engine_enforces_risk_tiers_and_side_effects() -> None:
    engine = PolicyEngine()

    read_only = engine.evaluate(_tool_meta("get_time", risk=ToolRiskLevel.READ_ONLY))
    assert read_only.decision is PolicyDecisionKind.ALLOW

    # Even if marked READ_ONLY, declaring side_effects=True requires approval.
    side_effect_meta = _tool_meta(
        "touch_state",
        risk=ToolRiskLevel.READ_ONLY,
        side_effects=True,
    )
    assert engine.evaluate(side_effect_meta).decision is PolicyDecisionKind.REQUIRE_APPROVAL

    write_decision = engine.evaluate(
        _tool_meta("write_note", risk=ToolRiskLevel.LOCAL_WRITE, side_effects=True)
    )
    assert write_decision.decision is PolicyDecisionKind.REQUIRE_APPROVAL

    destructive_decision = engine.evaluate(
        _tool_meta("wipe_folder", risk=ToolRiskLevel.DESTRUCTIVE, side_effects=True)
    )
    assert destructive_decision.decision is PolicyDecisionKind.DENY

    # Destructive tool only becomes approval-gated when explicitly permitted.
    gated_engine = PolicyEngine(PolicyConfig(allow_destructive_with_approval=True))
    assert (
        gated_engine.evaluate(
            _tool_meta("wipe_folder", risk=ToolRiskLevel.DESTRUCTIVE, side_effects=True)
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )


def test_policy_engine_enforces_allowlist_denylist_and_approval_overrides() -> None:
    engine = PolicyEngine(
        PolicyConfig(
            allowed_tools=frozenset({"search_files", "read_file", "blocked_tool"}),
            denied_tools=frozenset({"blocked_tool"}),
            approval_required_tools=frozenset({"read_file"}),
        )
    )

    assert (
        engine.evaluate(_tool_meta("blocked_tool")).decision
        is PolicyDecisionKind.DENY
    )
    assert (
        engine.evaluate(_tool_meta("unlisted_tool")).decision
        is PolicyDecisionKind.DENY
    )
    assert (
        engine.evaluate(_tool_meta("read_file")).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
    assert (
        engine.evaluate(_tool_meta("search_files")).decision
        is PolicyDecisionKind.ALLOW
    )


def test_policy_engine_confines_filesystem_tools_to_approved_directories(
    tmp_path: Path,
) -> None:
    approved_dir = tmp_path / "approved_notes"
    outside_dir = tmp_path / "private_secrets"
    approved_dir.mkdir()
    outside_dir.mkdir()

    fs_meta = _tool_meta(
        "read_text_file",
        category=ToolCategory.FILESYSTEM,
        risk=ToolRiskLevel.READ_ONLY,
    )

    # No approved directories -> default deny.
    unconfigured = PolicyEngine(PolicyConfig())
    assert (
        unconfigured.evaluate(fs_meta, {"path": str(approved_dir / "a.md")}).decision
        is PolicyDecisionKind.DENY
    )

    scoped = PolicyEngine(PolicyConfig(approved_directories=(approved_dir,)))
    assert (
        scoped.evaluate(fs_meta, {"path": str(approved_dir / "python.md")}).decision
        is PolicyDecisionKind.ALLOW
    )
    assert (
        scoped.evaluate(fs_meta, {"path": str(outside_dir / "creds.txt")}).decision
        is PolicyDecisionKind.DENY
    )
    assert (
        scoped.evaluate(
            fs_meta,
            {"path": str(approved_dir / ".." / "private_secrets" / "creds.txt")},
        ).decision
        is PolicyDecisionKind.DENY
    )
    assert (
        scoped.evaluate(fs_meta, {"path": "../private_secrets/creds.txt"}).decision
        is PolicyDecisionKind.DENY
    )


@pytest.mark.asyncio
async def test_deny_all_approval_handler_rejects_requests() -> None:
    handler = DenyAllApprovalHandler()
    request = ApprovalRequest(
        invocation_id=uuid4(),
        tool_name="write_note",
        risk_level=ToolRiskLevel.LOCAL_WRITE,
        reason="Requires approval.",
        arguments_preview={"path": "notes.md"},
    )
    decision = await handler.request_approval(request)

    assert decision.request_id == request.request_id
    assert decision.approved is False


def test_redact_sensitive_values_masks_secrets_recursively() -> None:
    cleaned = redact_sensitive_values(
        {
            "query": "Python notes",
            "api_key": "sk-super-secret",
            "nested": {"Authorization": "Bearer abc", "limit": 5},
        }
    )

    assert cleaned["query"] == "Python notes"
    assert cleaned["api_key"] == "[REDACTED]"
    assert cleaned["nested"]["Authorization"] == "[REDACTED]"
    assert cleaned["nested"]["limit"] == 5


@pytest.mark.asyncio
async def test_audit_repository_persists_redacted_records_across_restart(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "aura_audit.db"
    db1 = DatabaseManager(DatabaseConfig(db_path=db_path))
    repo1 = AuditRepository(db1)
    await db1.start()

    task_id = uuid4()
    conv_id = uuid4()
    inv1 = uuid4()
    inv2 = uuid4()

    rec1 = await repo1.record(
        invocation_id=inv1,
        conversation_id=conv_id,
        task_id=task_id,
        step_id="step-1",
        tool_name="search_files",
        risk_level=ToolRiskLevel.READ_ONLY,
        policy_decision=PolicyDecisionKind.ALLOW,
        approval_status=ApprovalStatus.NOT_REQUIRED,
        execution_status=ToolExecutionStatus.SUCCEEDED,
        arguments={"query": "Python", "access_token": "secret-token"},
        summary="Found 2 files.",
        attempts=1,
        duration_ms=14,
    )
    await repo1.record(
        invocation_id=inv2,
        conversation_id=conv_id,
        task_id=task_id,
        step_id="step-2",
        tool_name="delete_file",
        risk_level=ToolRiskLevel.DESTRUCTIVE,
        policy_decision=PolicyDecisionKind.DENY,
        approval_status=ApprovalStatus.NOT_REQUIRED,
        execution_status=ToolExecutionStatus.DENIED,
        arguments={"path": "C:/Windows/System32"},
        error="Destructive tool disabled by policy.",
    )
    assert rec1.arguments["access_token"] == "[REDACTED]"
    assert rec1.created_at.tzinfo is not None

    await db1.stop()

    db2 = DatabaseManager(DatabaseConfig(db_path=db_path))
    repo2 = AuditRepository(db2)
    await db2.start()
    try:
        all_for_task = await repo2.list_records(task_id=task_id)
        assert len(all_for_task) == 2

        denied = await repo2.list_records(execution_status=ToolExecutionStatus.DENIED)
        assert len(denied) == 1
        assert denied[0].tool_name == "delete_file"
        assert denied[0].invocation_id == inv2

        by_tool = await repo2.list_records(tool_name="search_files")
        assert len(by_tool) == 1
        assert by_tool[0].arguments["access_token"] == "[REDACTED]"
        assert by_tool[0].summary == "Found 2 files."
    finally:
        await db2.stop()
