"""Unit tests for ToolExecutor lifecycle, policy, approval, retries, validation, and audits."""

import asyncio
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import Field

from aura.agent import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStatus,
    AuditRepository,
    ExecutionLimits,
    PolicyConfig,
    PolicyDecisionKind,
    PolicyEngine,
    ToolExecutor,
)
from aura.storage import DatabaseConfig, DatabaseManager
from aura.tools import (
    FunctionTool,
    StrictToolModel,
    ToolExecutionError,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolMetadata,
    ToolRegistry,
    ToolRiskLevel,
)


class _EchoInput(StrictToolModel):
    text: str = Field(min_length=1)
    api_key: str | None = None


class _EchoOutput(StrictToolModel):
    reply: str


class _ApprovingHandler:
    def __init__(self, *, approve: bool, note: str | None = None) -> None:
        self._approve = approve
        self._note = note
        self.requests: list[ApprovalRequest] = []

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=self._approve,
            decided_by="test_user",
            note=self._note,
        )


@pytest.mark.asyncio
async def test_executor_runs_read_only_tool_and_records_redacted_audit(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "exec.db"))
    await db.start()
    audit_repo = AuditRepository(db)

    async def echo(params: _EchoInput) -> _EchoOutput:
        return _EchoOutput(reply=f"echo:{params.text}")

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="echo_text",
                description="Echoes text safely without side effects.",
                risk_level=ToolRiskLevel.READ_ONLY,
            ),
            input_model=_EchoInput,
            output_model=_EchoOutput,
            handler=echo,
        )
    )

    executor = ToolExecutor(registry, PolicyEngine(), audit_repository=audit_repo)
    task_id = uuid4()
    try:
        result = await executor.execute(
            ToolInvocationRequest(
                tool_name="echo_text",
                arguments={"text": "hello", "api_key": "sk-secret-123"},
                step_id="step-1",
            ),
            task_id=task_id,
        )

        assert result.status is ToolExecutionStatus.SUCCEEDED
        assert result.output == {"reply": "echo:hello"}
        assert result.attempts == 1
        assert result.truncated is False

        records = await audit_repo.list_records(task_id=task_id)
        assert len(records) == 1
        assert records[0].policy_decision is PolicyDecisionKind.ALLOW
        assert records[0].approval_status is ApprovalStatus.NOT_REQUIRED
        assert records[0].execution_status is ToolExecutionStatus.SUCCEEDED
        assert records[0].arguments["api_key"] == "[REDACTED]"
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_executor_blocks_denied_and_invalid_invocations_with_audit(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "exec.db"))
    await db.start()
    audit_repo = AuditRepository(db)

    called = False

    async def danger(params: _EchoInput) -> _EchoOutput:
        nonlocal called
        called = True
        return _EchoOutput(reply=params.text)

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="wipe_disk",
                description="Destructive tool blocked by default policy.",
                risk_level=ToolRiskLevel.DESTRUCTIVE,
                side_effects=True,
            ),
            input_model=_EchoInput,
            output_model=_EchoOutput,
            handler=danger,
        )
    )
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="safe_read",
                description="Read-only tool for validation tests.",
            ),
            input_model=_EchoInput,
            output_model=_EchoOutput,
            handler=danger,
        )
    )

    executor = ToolExecutor(registry, PolicyEngine(), audit_repository=audit_repo)
    try:
        denied = await executor.execute(
            ToolInvocationRequest(tool_name="wipe_disk", arguments={"text": "go"})
        )
        assert denied.status is ToolExecutionStatus.DENIED
        assert called is False

        invalid = await executor.execute(
            ToolInvocationRequest(
                tool_name="safe_read",
                arguments={"text": "ok", "extra_injected": "bad"},
            )
        )
        assert invalid.status is ToolExecutionStatus.VALIDATION_ERROR
        assert called is False

        missing = await executor.execute(
            ToolInvocationRequest(tool_name="nonexistent_tool", arguments={})
        )
        assert missing.status is ToolExecutionStatus.VALIDATION_ERROR

        records = await audit_repo.list_records()
        assert len(records) == 3
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_executor_enforces_approval_gate_for_write_tools(tmp_path: Path) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "exec.db"))
    await db.start()
    audit_repo = AuditRepository(db)

    runs = 0

    async def write_note(params: _EchoInput) -> _EchoOutput:
        nonlocal runs
        runs += 1
        return _EchoOutput(reply=f"wrote:{params.text}")

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="write_note",
                description="Writes a local note file.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
            ),
            input_model=_EchoInput,
            output_model=_EchoOutput,
            handler=write_note,
        )
    )

    executor = ToolExecutor(registry, PolicyEngine(), audit_repository=audit_repo)
    try:
        # Default DenyAllApprovalHandler rejects execution.
        rejected = await executor.execute(
            ToolInvocationRequest(tool_name="write_note", arguments={"text": "draft"})
        )
        assert rejected.status is ToolExecutionStatus.APPROVAL_REQUIRED
        assert runs == 0

        # Explicit user approval allows execution and redacts secrets in preview.
        approver = _ApprovingHandler(approve=True)
        allowed = await executor.execute(
            ToolInvocationRequest(
                tool_name="write_note",
                arguments={"text": "final", "api_key": "sk-hide-me"},
            ),
            approval_handler=approver,
        )
        assert allowed.status is ToolExecutionStatus.SUCCEEDED
        assert allowed.output == {"reply": "wrote:final"}
        assert runs == 1
        assert approver.requests[0].arguments_preview["api_key"] == "[REDACTED]"

        records = await audit_repo.list_records(tool_name="write_note")
        assert {r.approval_status for r in records} == {
            ApprovalStatus.DENIED,
            ApprovalStatus.APPROVED,
        }
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_executor_retries_idempotent_transient_failures_but_never_non_idempotent() -> None:
    sleep_delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_delays.append(seconds)

    flaky_calls = 0

    async def flaky_read(params: _EchoInput) -> _EchoOutput:
        nonlocal flaky_calls
        flaky_calls += 1
        if flaky_calls < 3:
            raise ToolExecutionError("temporary lock", retryable=True)
        return _EchoOutput(reply="recovered")

    write_calls = 0

    async def flaky_write(params: _EchoInput) -> _EchoOutput:
        nonlocal write_calls
        write_calls += 1
        raise ToolExecutionError("partial failure", retryable=True)

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="flaky_read",
                description="Retryable idempotent read tool.",
                risk_level=ToolRiskLevel.READ_ONLY,
                idempotent=True,
                retryable=True,
            ),
            input_model=_EchoInput,
            output_model=_EchoOutput,
            handler=flaky_read,
        )
    )
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="flaky_write",
                description="Non-idempotent write tool that must not auto-retry.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                retryable=True,
            ),
            input_model=_EchoInput,
            output_model=_EchoOutput,
            handler=flaky_write,
        )
    )

    executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig()),
        limits=ExecutionLimits(max_retries_per_tool_call=2),
        retry_delay_seconds=0.1,
        sleep=fake_sleep,
        require_audit_for_protected=False,
    )

    ok = await executor.execute(
        ToolInvocationRequest(tool_name="flaky_read", arguments={"text": "ping"})
    )
    assert ok.status is ToolExecutionStatus.SUCCEEDED
    assert ok.attempts == 3
    assert sleep_delays == [0.1, 0.2]

    failed = await executor.execute(
        ToolInvocationRequest(tool_name="flaky_write", arguments={"text": "write"}),
        approval_handler=_ApprovingHandler(approve=True),
    )
    assert failed.status is ToolExecutionStatus.FAILED
    assert failed.attempts == 1
    assert write_calls == 1


@pytest.mark.asyncio
async def test_executor_enforces_timeout_cancellation_and_output_size_limits() -> None:
    started = asyncio.Event()
    blocker = asyncio.Event()

    async def slow_tool(params: _EchoInput) -> _EchoOutput:
        started.set()
        await blocker.wait()
        return _EchoOutput(reply=params.text)

    async def huge_tool(params: _EchoInput) -> _EchoOutput:
        return _EchoOutput(reply="x" * 2000)

    async def bad_output_tool(params: _EchoInput) -> _EchoOutput:
        return "not-a-model"  # type: ignore[return-value]

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="slow_tool",
                description="Blocks to test timeout and cancellation.",
                timeout_seconds=0.03,
            ),
            input_model=_EchoInput,
            output_model=_EchoOutput,
            handler=slow_tool,
        )
    )
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="huge_tool",
                description="Returns oversized payload to verify truncation.",
                max_output_chars=256,
            ),
            input_model=_EchoInput,
            output_model=_EchoOutput,
            handler=huge_tool,
        )
    )
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="bad_output",
                description="Returns invalid output type.",
            ),
            input_model=_EchoInput,
            output_model=_EchoOutput,
            handler=bad_output_tool,
        )
    )

    executor = ToolExecutor(registry, PolicyEngine())

    timed_out = await executor.execute(
        ToolInvocationRequest(tool_name="slow_tool", arguments={"text": "wait"})
    )
    assert timed_out.status is ToolExecutionStatus.TIMED_OUT

    # Cancellation must propagate immediately.
    started.clear()
    task = asyncio.create_task(
        executor.execute(ToolInvocationRequest(tool_name="slow_tool", arguments={"text": "cancel"}))
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    bounded = await executor.execute(
        ToolInvocationRequest(tool_name="huge_tool", arguments={"text": "go"})
    )
    assert bounded.status is ToolExecutionStatus.SUCCEEDED
    assert bounded.truncated is True
    assert bounded.output is not None
    assert len(str(bounded.output)) <= 260

    bad = await executor.execute(
        ToolInvocationRequest(tool_name="bad_output", arguments={"text": "go"})
    )
    assert bad.status is ToolExecutionStatus.FAILED
    assert bad.error is not None and "_EchoOutput" in bad.error
