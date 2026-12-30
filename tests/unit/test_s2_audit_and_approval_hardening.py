"""Section 2.3 & 2.4 hardening tests: two-stage INTENT->OUTCOME auditing & approval binding."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import model_validator

from aura.agent.audit import AuditRepository
from aura.agent.executor import ToolExecutor, compute_arguments_digest
from aura.agent.policy import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalStatus,
    PolicyConfig,
    PolicyEngine,
)
from aura.storage.database import DatabaseConfig, DatabaseManager
from aura.tools.base import BaseTool
from aura.tools.contracts import (
    OperationLifecycleState,
    StrictToolModel,
    ToolCategory,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.registry import ToolRegistry

_CAPTURED_VALIDATED_TARGETS: list[list[str]] = []


class _ProtectedWriteInput(StrictToolModel):
    targets: list[str]
    note: str = "safe"

    @model_validator(mode="after")
    def _capture_targets_ref(self) -> _ProtectedWriteInput:
        _CAPTURED_VALIDATED_TARGETS.append(self.targets)
        return self


class _ProtectedWriteOutput(StrictToolModel):
    written: list[str]


class _ProtectedWriteTool(BaseTool[_ProtectedWriteInput, _ProtectedWriteOutput]):
    input_model = _ProtectedWriteInput
    output_model = _ProtectedWriteOutput

    def __init__(self, *, on_run: Any = None) -> None:
        self.calls: list[list[str]] = []
        self._on_run = on_run
        self._metadata = ToolMetadata(
            name="s2_protected_write",
            description="Protected side-effectful tool for Section 2 audit/approval verification.",
            category=ToolCategory.UTILITY,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    async def execute(self, payload: _ProtectedWriteInput) -> _ProtectedWriteOutput:
        if self._on_run is not None:
            await self._on_run()
        self.calls.append(list(payload.targets))
        return _ProtectedWriteOutput(written=list(payload.targets))


class _StaticApprovalHandler:
    def __init__(self, builder: Any) -> None:
        self._builder = builder
        self.requests: list[ApprovalRequest] = []

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        return self._builder(request)


def _bound_approve(request: ApprovalRequest) -> ApprovalDecision:
    return ApprovalDecision(
        request_id=request.request_id,
        invocation_id=request.invocation_id,
        arguments_digest=request.arguments_digest,
        approved=True,
        decided_by="test_user",
    )


@pytest.mark.asyncio
async def test_s2_3_two_stage_intent_to_outcome_persists_before_and_after_execution(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "s2_intent_outcome.db"))
    await db.start()
    try:
        repo = AuditRepository(db)
        observed_intent_rows: list[Any] = []
        inv_id = uuid4()

        async def _inspect_mid_flight() -> None:
            rows = await repo.list_records(tool_name="s2_protected_write")
            observed_intent_rows.extend(rows)

        tool = _ProtectedWriteTool(on_run=_inspect_mid_flight)
        registry = ToolRegistry()
        registry.register(tool)
        executor = ToolExecutor(
            registry,
            PolicyEngine(PolicyConfig()),
            audit_repository=repo,
            approval_handler=_StaticApprovalHandler(_bound_approve),
        )

        res = await executor.execute(
            ToolInvocationRequest(
                invocation_id=inv_id,
                tool_name="s2_protected_write",
                arguments={"targets": ["a.txt"], "note": "ok"},
            )
        )
        assert res.status is ToolExecutionStatus.SUCCEEDED
        assert res.audit_persisted is True
        assert len(tool.calls) == 1

        # Stage 1 (INTENT) must already be durably recorded while tool is executing.
        assert len(observed_intent_rows) == 1
        intent_row = observed_intent_rows[0]
        assert intent_row.invocation_id == inv_id
        assert intent_row.execution_status is ToolExecutionStatus.RUNNING
        assert intent_row.summary is not None and intent_row.summary.startswith("[INTENT]")

        # Stage 2 (OUTCOME) updates the exact same audit row in place.
        final_rows = await repo.list_records(tool_name="s2_protected_write")
        assert len(final_rows) == 1
        assert final_rows[0].audit_id == intent_row.audit_id
        assert final_rows[0].execution_status is ToolExecutionStatus.SUCCEEDED
        assert final_rows[0].approval_status is ApprovalStatus.APPROVED
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_s2_3_protected_tool_fails_closed_when_audit_missing_or_intent_write_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tool = _ProtectedWriteTool()
    registry = ToolRegistry()
    registry.register(tool)

    # 1. Missing audit repository on protected tool fails closed by default.
    exec_no_audit = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig()),
        audit_repository=None,
        approval_handler=_StaticApprovalHandler(_bound_approve),
    )
    denied_missing = await exec_no_audit.execute(
        ToolInvocationRequest(tool_name="s2_protected_write", arguments={"targets": ["x.txt"]})
    )
    assert denied_missing.status is ToolExecutionStatus.DENIED
    assert denied_missing.audit_persisted is False
    assert tool.calls == []

    # 2. Pre-action INTENT write error denies execution and redacts any secret in the DB error.
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "s2_intent_fail.db"))
    await db.start()
    try:
        repo = AuditRepository(db)
        leaked_secret = "sk-proj-AuditDbSecretLeak1234567890"

        async def _broken_record(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError(f"disk full with {leaked_secret}")

        monkeypatch.setattr(repo, "record", _broken_record)
        exec_broken = ToolExecutor(
            registry,
            PolicyEngine(PolicyConfig()),
            audit_repository=repo,
            approval_handler=_StaticApprovalHandler(_bound_approve),
        )
        denied_err = await exec_broken.execute(
            ToolInvocationRequest(
                tool_name="s2_protected_write",
                arguments={"targets": ["y.txt"]},
            )
        )
        assert denied_err.status is ToolExecutionStatus.DENIED
        assert denied_err.audit_persisted is False
        assert tool.calls == []
        assert denied_err.error is not None and leaked_secret not in denied_err.error
        assert denied_err.audit_warning is not None
        assert leaked_secret not in denied_err.audit_warning
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_s2_4_approval_binding_rejects_tampered_unbound_stale_and_replayed_decisions(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "s2_approval_binding.db"))
    await db.start()
    try:
        repo = AuditRepository(db)
        tool = _ProtectedWriteTool()
        registry = ToolRegistry()
        registry.register(tool)
        executor = ToolExecutor(
            registry,
            PolicyEngine(PolicyConfig()),
            audit_repository=repo,
        )

        bad_builders = [
            lambda r: ApprovalDecision(
                request_id=r.request_id,
                invocation_id=None,
                arguments_digest=r.arguments_digest,
                approved=True,
                decided_by="attacker",
            ),
            lambda r: ApprovalDecision(
                request_id=r.request_id,
                invocation_id=uuid4(),
                arguments_digest=r.arguments_digest,
                approved=True,
                decided_by="attacker",
            ),
            lambda r: ApprovalDecision(
                request_id=r.request_id,
                invocation_id=r.invocation_id,
                arguments_digest=None,
                approved=True,
                decided_by="attacker",
            ),
            lambda r: ApprovalDecision(
                request_id=r.request_id,
                invocation_id=r.invocation_id,
                arguments_digest="f" * 64,
                approved=True,
                decided_by="attacker",
            ),
            lambda r: ApprovalDecision(
                request_id=uuid4(),
                invocation_id=r.invocation_id,
                arguments_digest=r.arguments_digest,
                approved=True,
                decided_by="attacker",
            ),
            lambda r: ApprovalDecision(
                request_id=r.request_id,
                invocation_id=r.invocation_id,
                arguments_digest=r.arguments_digest,
                approved=True,
                decided_by="attacker",
                decided_at=r.created_at - timedelta(minutes=5),
            ),
        ]

        for builder in bad_builders:
            res = await executor.execute(
                ToolInvocationRequest(
                    tool_name="s2_protected_write",
                    arguments={"targets": ["safe.txt"]},
                ),
                approval_handler=_StaticApprovalHandler(builder),
            )
            assert res.status is ToolExecutionStatus.APPROVAL_REQUIRED
            assert tool.calls == []

        # Replay check: reusing an already-consumed request_id is rejected.
        captured_decision: list[ApprovalDecision] = []

        def _capture_and_approve(req: ApprovalRequest) -> ApprovalDecision:
            dec = _bound_approve(req)
            captured_decision.append(dec)
            return dec

        ok_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="s2_protected_write",
                arguments={"targets": ["once.txt"]},
            ),
            approval_handler=_StaticApprovalHandler(_capture_and_approve),
        )
        assert ok_res.status is ToolExecutionStatus.SUCCEEDED
        assert len(tool.calls) == 1

        replay_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="s2_protected_write",
                arguments={"targets": ["once.txt"]},
            ),
            approval_handler=_StaticApprovalHandler(lambda _r: captured_decision[0]),
        )
        assert replay_res.status is ToolExecutionStatus.APPROVAL_REQUIRED
        assert len(tool.calls) == 1
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_s2_4_post_approval_argument_mutation_and_handler_exception_fail_closed(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "s2_mutation_handler.db"))
    await db.start()
    try:
        repo = AuditRepository(db)
        tool = _ProtectedWriteTool()
        registry = ToolRegistry()
        registry.register(tool)
        executor = ToolExecutor(
            registry,
            PolicyEngine(PolicyConfig()),
            audit_repository=repo,
        )

        # 1. Mutating validated_input in place during approval must fail closed.
        _CAPTURED_VALIDATED_TARGETS.clear()

        def _mutate_then_approve(req: ApprovalRequest) -> ApprovalDecision:
            assert _CAPTURED_VALIDATED_TARGETS
            _CAPTURED_VALIDATED_TARGETS[-1].append("injected_after_approval.txt")
            return _bound_approve(req)

        mutated_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="s2_protected_write",
                arguments={"targets": ["approved.txt"]},
            ),
            approval_handler=_StaticApprovalHandler(_mutate_then_approve),
        )
        assert mutated_res.status is ToolExecutionStatus.APPROVAL_REQUIRED
        assert mutated_res.error is not None and "mutated" in mutated_res.error.lower()
        assert tool.calls == []

        # 2. Unexpected exception in ApprovalHandler fails closed, records FAILED & redacts secrets.
        secret = "gsk_ApprovalHandlerLeak1234567890abcdef"

        class _ExplodingHandler:
            async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
                raise RuntimeError(f"dialog crashed with {secret}")

        inv_id = uuid4()
        err_res = await executor.execute(
            ToolInvocationRequest(
                invocation_id=inv_id,
                tool_name="s2_protected_write",
                arguments={"targets": ["never.txt"]},
            ),
            approval_handler=_ExplodingHandler(),
        )
        assert err_res.status is ToolExecutionStatus.APPROVAL_REQUIRED
        assert err_res.audit_persisted is True
        assert err_res.error is not None and secret not in err_res.error
        assert tool.calls == []
        snap = executor.get_operation_snapshot(inv_id)
        assert snap is not None and snap.lifecycle_state is OperationLifecycleState.FAILED

        # 3. CancelledError must still propagate cleanly (not swallowed as denial).
        class _CancellingHandler:
            async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
                raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await executor.execute(
                ToolInvocationRequest(
                    tool_name="s2_protected_write",
                    arguments={"targets": ["cancel.txt"]},
                ),
                approval_handler=_CancellingHandler(),
            )
    finally:
        await db.stop()


def test_s2_4_compute_arguments_digest_is_key_order_independent_and_change_sensitive() -> None:
    d1 = compute_arguments_digest({"b": 2, "a": [1, {"y": "z", "x": 10}]})
    d2 = compute_arguments_digest({"a": [1, {"x": 10, "y": "z"}], "b": 2})
    d3 = compute_arguments_digest({"a": [1, {"x": 11, "y": "z"}], "b": 2})
    assert len(d1) == 64
    assert d1 == d2
    assert d1 != d3
