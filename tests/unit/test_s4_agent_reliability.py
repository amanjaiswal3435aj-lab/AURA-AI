"""Reliability, worker-thread lifecycle, two-stage audit, and approval-binding tests (S4)."""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import Field

from aura.agent import (
    ApprovalDecision,
    ApprovalRequest,
    AuditRepository,
    PolicyConfig,
    PolicyEngine,
    ToolExecutor,
)
from aura.storage import DatabaseConfig, DatabaseManager
from aura.tools import (
    FunctionTool,
    OperationLifecycleState,
    StrictToolModel,
    ToolExecutionError,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolMetadata,
    ToolRegistry,
    ToolRiskLevel,
)


class _SimpleInput(StrictToolModel):
    value: str = Field(min_length=1)


class _SimpleOutput(StrictToolModel):
    result: str


class _BoundApproveHandler:
    def __init__(self) -> None:
        self.last_request: ApprovalRequest | None = None

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.last_request = request
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="s4_test",
        )


@pytest.mark.asyncio
async def test_blocking_worker_thread_timeout_reports_outcome_unknown_and_reconciles(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "s4_worker.db"))
    await db.start()
    audit_repo = AuditRepository(db)

    worker_started = threading.Event()
    release_worker = threading.Event()
    runs = 0

    def _blocking_write(value: str) -> str:
        nonlocal runs
        runs += 1
        worker_started.set()
        release_worker.wait(timeout=2.0)
        return f"committed:{value}"

    async def write_tool(params: _SimpleInput) -> _SimpleOutput:
        out = await asyncio.to_thread(_blocking_write, params.value)
        return _SimpleOutput(result=out)

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="slow_side_effect",
                description="Side-effectful tool running in a blocking worker thread.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                retryable=True,
                timeout_seconds=0.06,
            ),
            input_model=_SimpleInput,
            output_model=_SimpleOutput,
            handler=write_tool,
        )
    )

    executor = ToolExecutor(registry, PolicyEngine(), audit_repository=audit_repo)
    req = ToolInvocationRequest(tool_name="slow_side_effect", arguments={"value": "alpha"})

    try:
        res = await executor.execute(req, approval_handler=_BoundApproveHandler())
        assert worker_started.is_set()
        # Must truthfully report OUTCOME_UNKNOWN rather than falsely claiming it was stopped.
        assert res.status is ToolExecutionStatus.OUTCOME_UNKNOWN
        assert res.lifecycle_state is OperationLifecycleState.OUTCOME_UNKNOWN
        assert res.attempts == 1
        assert runs == 1

        snap = executor.get_operation_snapshot(req.invocation_id)
        assert snap is not None
        assert snap.lifecycle_state is OperationLifecycleState.OUTCOME_UNKNOWN
        assert snap.worker_active is True
        assert snap.reconciled is False

        records_mid = await audit_repo.list_records(tool_name="slow_side_effect")
        assert len(records_mid) == 1
        assert records_mid[0].execution_status is ToolExecutionStatus.OUTCOME_UNKNOWN

        # Release the blocking worker thread and verify deterministic reconciliation.
        release_worker.set()
        await executor.wait_for_reconciliations(timeout=2.0)

        snap_after = executor.get_operation_snapshot(req.invocation_id)
        assert snap_after is not None
        assert snap_after.reconciled is True
        assert snap_after.worker_active is False
        assert snap_after.lifecycle_state is OperationLifecycleState.SUCCEEDED

        records_final = await audit_repo.list_records(tool_name="slow_side_effect")
        assert len(records_final) == 1
        assert records_final[0].execution_status is ToolExecutionStatus.SUCCEEDED
        assert records_final[0].summary is not None
        assert "[RECONCILED]" in records_final[0].summary
    finally:
        release_worker.set()
        await executor.wait_for_reconciliations(timeout=2.0)
        await db.stop()


@pytest.mark.asyncio
async def test_cancellation_during_blocking_side_effect_tracks_cancel_requested_and_reconciles(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "s4_cancel.db"))
    await db.start()
    audit_repo = AuditRepository(db)

    worker_started = threading.Event()
    release_worker = threading.Event()

    def _blocking_write(value: str) -> str:
        worker_started.set()
        release_worker.wait(timeout=2.0)
        return f"done:{value}"

    async def write_tool(params: _SimpleInput) -> _SimpleOutput:
        out = await asyncio.to_thread(_blocking_write, params.value)
        return _SimpleOutput(result=out)

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="cancellable_write",
                description="Blocking side-effect tool used to test cancellation truthfulness.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                timeout_seconds=5.0,
            ),
            input_model=_SimpleInput,
            output_model=_SimpleOutput,
            handler=write_tool,
        )
    )

    executor = ToolExecutor(registry, PolicyEngine(), audit_repository=audit_repo)
    req = ToolInvocationRequest(tool_name="cancellable_write", arguments={"value": "beta"})
    try:
        run_task = asyncio.create_task(
            executor.execute(req, approval_handler=_BoundApproveHandler())
        )
        for _ in range(50):
            if worker_started.is_set():
                break
            await asyncio.sleep(0.01)
        assert worker_started.is_set()

        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task

        snap = executor.get_operation_snapshot(req.invocation_id)
        assert snap is not None
        assert snap.lifecycle_state is OperationLifecycleState.CANCEL_REQUESTED
        assert snap.worker_active is True

        records_mid = await audit_repo.list_records(tool_name="cancellable_write")
        assert len(records_mid) == 1
        assert records_mid[0].execution_status is ToolExecutionStatus.OUTCOME_UNKNOWN

        release_worker.set()
        await executor.wait_for_reconciliations(timeout=2.0)

        snap_final = executor.get_operation_snapshot(req.invocation_id)
        assert snap_final is not None
        assert snap_final.reconciled is True
        assert snap_final.worker_active is False
        assert snap_final.lifecycle_state is OperationLifecycleState.SUCCEEDED
    finally:
        release_worker.set()
        await executor.wait_for_reconciliations(timeout=2.0)
        await db.stop()


@pytest.mark.asyncio
async def test_two_stage_audit_fails_closed_on_intent_error_and_preserves_action_success() -> None:
    side_effect_runs = 0

    async def protected_write(params: _SimpleInput) -> _SimpleOutput:
        nonlocal side_effect_runs
        side_effect_runs += 1
        return _SimpleOutput(result=f"done:{params.value}")

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="protected_write",
                description="Protected write tool requiring two-stage audit.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
            ),
            input_model=_SimpleInput,
            output_model=_SimpleOutput,
            handler=protected_write,
        )
    )

    class _FailingIntentAudit:
        async def record(self, **kwargs):
            raise RuntimeError("sqlite disk full on intent")

        async def update_outcome(self, *args, **kwargs):
            raise RuntimeError("unused")

    # 1. Pre-action INTENT audit failure MUST deny execution (fail closed; tool never runs).
    exec_fail_closed = ToolExecutor(
        registry,
        PolicyEngine(),
        audit_repository=_FailingIntentAudit(),  # type: ignore[arg-type]
    )
    denied = await exec_fail_closed.execute(
        ToolInvocationRequest(tool_name="protected_write", arguments={"value": "blocked"}),
        approval_handler=_BoundApproveHandler(),
    )
    assert denied.status is ToolExecutionStatus.DENIED
    assert denied.audit_persisted is False
    assert side_effect_runs == 0

    # 2. If action succeeds but final outcome audit fails, action MUST still report SUCCEEDED
    # with explicit audit_persisted=False + audit_warning.
    class _FailingFinalizeAudit:
        def __init__(self) -> None:
            self.intent_recorded = False

        async def record(self, **kwargs):
            self.intent_recorded = True

            class _Stub:
                audit_id = uuid4()

            return _Stub()

        async def update_outcome(self, *args, **kwargs):
            raise RuntimeError("sqlite locked on finalize")

    finalize_audit = _FailingFinalizeAudit()
    exec_finalize_fail = ToolExecutor(
        registry,
        PolicyEngine(),
        audit_repository=finalize_audit,  # type: ignore[arg-type]
    )
    ok = await exec_finalize_fail.execute(
        ToolInvocationRequest(tool_name="protected_write", arguments={"value": "saved"}),
        approval_handler=_BoundApproveHandler(),
    )
    assert finalize_audit.intent_recorded is True
    assert side_effect_runs == 1
    assert ok.status is ToolExecutionStatus.SUCCEEDED
    assert ok.output == {"result": "done:saved"}
    assert ok.audit_persisted is False
    assert ok.audit_warning is not None
    assert "Audit persistence failed" in ok.audit_warning


@pytest.mark.asyncio
async def test_approval_rejects_mismatched_replayed_tampered_and_stale_decisions() -> None:
    runs = 0

    async def write_op(params: _SimpleInput) -> _SimpleOutput:
        nonlocal runs
        runs += 1
        return _SimpleOutput(result=params.value)

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="guarded_write",
                description="Write tool verifying approval binding and anti-replay.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
            ),
            input_model=_SimpleInput,
            output_model=_SimpleOutput,
            handler=write_op,
        )
    )
    executor = ToolExecutor(
        registry, PolicyEngine(PolicyConfig()), require_audit_for_protected=False
    )

    # 1. Mismatched request_id rejected.
    class _WrongRequestIdHandler:
        async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            return ApprovalDecision(request_id=uuid4(), approved=True, decided_by="spoof")

    res_wrong_id = await executor.execute(
        ToolInvocationRequest(tool_name="guarded_write", arguments={"value": "a"}),
        approval_handler=_WrongRequestIdHandler(),
    )
    assert res_wrong_id.status is ToolExecutionStatus.APPROVAL_REQUIRED
    assert runs == 0

    # 2. Tampered arguments_digest rejected.
    class _WrongDigestHandler:
        async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            return ApprovalDecision(
                request_id=request.request_id,
                invocation_id=request.invocation_id,
                arguments_digest="0" * 64,
                approved=True,
                decided_by="tampered",
            )

    res_wrong_digest = await executor.execute(
        ToolInvocationRequest(tool_name="guarded_write", arguments={"value": "b"}),
        approval_handler=_WrongDigestHandler(),
    )
    assert res_wrong_digest.status is ToolExecutionStatus.APPROVAL_REQUIRED
    assert runs == 0

    # 3. Stale approval (decided_at older than request creation) rejected.
    class _StaleHandler:
        async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            return ApprovalDecision(
                request_id=request.request_id,
                approved=True,
                decided_by="stale",
                decided_at=datetime.now(UTC) - timedelta(seconds=30),
            )

    res_stale = await executor.execute(
        ToolInvocationRequest(tool_name="guarded_write", arguments={"value": "c"}),
        approval_handler=_StaleHandler(),
    )
    assert res_stale.status is ToolExecutionStatus.APPROVAL_REQUIRED
    assert runs == 0

    # 4. Replaying an already-consumed ApprovalDecision rejected.
    legit_handler = _BoundApproveHandler()
    first = await executor.execute(
        ToolInvocationRequest(tool_name="guarded_write", arguments={"value": "legit"}),
        approval_handler=legit_handler,
    )
    assert first.status is ToolExecutionStatus.SUCCEEDED
    assert runs == 1
    assert legit_handler.last_request is not None
    consumed_id = legit_handler.last_request.request_id

    class _ReplayHandler:
        async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            return ApprovalDecision(request_id=consumed_id, approved=True, decided_by="replay")

    replayed = await executor.execute(
        ToolInvocationRequest(tool_name="guarded_write", arguments={"value": "second"}),
        approval_handler=_ReplayHandler(),
    )
    assert replayed.status is ToolExecutionStatus.APPROVAL_REQUIRED
    assert runs == 1


@pytest.mark.asyncio
async def test_audit_redacts_secrets_from_error_messages_and_summaries(tmp_path: Path) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "s4_redact.db"))
    await db.start()
    audit_repo = AuditRepository(db)

    leaked_secret = "sk-" + "SecretKey9876543210ABCDEF"

    async def leaky_tool(params: _SimpleInput) -> _SimpleOutput:
        raise ToolExecutionError(f"Upstream call failed using {leaked_secret}")

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="leaky_tool",
                description="Raises an error containing a secret token.",
                risk_level=ToolRiskLevel.READ_ONLY,
            ),
            input_model=_SimpleInput,
            output_model=_SimpleOutput,
            handler=leaky_tool,
        )
    )
    executor = ToolExecutor(registry, PolicyEngine(), audit_repository=audit_repo)
    try:
        res = await executor.execute(
            ToolInvocationRequest(tool_name="leaky_tool", arguments={"value": "go"})
        )
        assert res.status is ToolExecutionStatus.FAILED
        assert res.error is not None
        assert leaked_secret not in res.error
        assert "[REDACTED]" in res.error

        records = await audit_repo.list_records(tool_name="leaky_tool")
        assert len(records) == 1
        assert records[0].error is not None
        assert leaked_secret not in records[0].error
        assert "[REDACTED]" in records[0].error
    finally:
        await db.stop()
