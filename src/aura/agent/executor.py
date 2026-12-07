"""Controlled tool execution lifecycle with policy, approval, retries, and auditing."""

import asyncio
import hashlib
import json
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from aura.agent.audit import (
    AuditRepository,
    redact_sensitive_text,
    redact_sensitive_values,
)
from aura.agent.policy import (
    ApprovalDecision,
    ApprovalHandler,
    ApprovalRequest,
    ApprovalStatus,
    DenyAllApprovalHandler,
    ExecutionLimits,
    PolicyDecisionKind,
    PolicyEngine,
)
from aura.tools.base import Tool, validate_tool_input, validate_tool_output
from aura.tools.contracts import (
    OperationLifecycleState,
    ToolExecutionResult,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolRiskLevel,
)
from aura.tools.exceptions import (
    ToolExecutionError,
    ToolNotFoundError,
    ToolResultValidationError,
    ToolValidationError,
)
from aura.tools.registry import ToolRegistry

SleepFunc = Callable[[float], Awaitable[None]]

_MAX_TRACKED_OPERATIONS = 500
_MAX_CONSUMED_APPROVALS = 1000
_STALE_APPROVAL_SKEW_SECONDS = 1.0
_DEFAULT_APPROVAL_TTL_SECONDS = 300.0
_CANCEL_GRACE_SECONDS = 0.05


class OperationSnapshot(BaseModel):
    """Tracked lifecycle snapshot for one tool invocation, including worker reconciliation."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    invocation_id: UUID
    tool_name: str
    lifecycle_state: OperationLifecycleState
    side_effects: bool
    worker_active: bool = False
    reconciled: bool = False
    reconciled_outcome: str | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


def compute_arguments_digest(arguments: dict[str, Any]) -> str:
    """Return a deterministic SHA-256 hex digest binding approval to exact arguments."""
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _truncate_strings_recursively(value: Any, max_len: int) -> Any:
    """Trim long string leaves inside a JSON-serializable structure."""
    if isinstance(value, str):
        if len(value) > max_len:
            cut = max(1, max_len - 14)
            return value[:cut] + "...[truncated]"
        return value
    if isinstance(value, dict):
        return {k: _truncate_strings_recursively(v, max_len) for k, v in value.items()}
    if isinstance(value, list):
        return [_truncate_strings_recursively(item, max_len) for item in value]
    return value


def _bound_output_payload(
    payload: dict[str, Any],
    max_chars: int,
) -> tuple[dict[str, Any], bool]:
    """Ensure serialized tool output fits within metadata.max_output_chars."""
    serialized = json.dumps(payload, ensure_ascii=False)
    if len(serialized) <= max_chars:
        return payload, False

    shrunk = _truncate_strings_recursively(payload, max(64, max_chars // 4))
    shrunk_serialized = json.dumps(shrunk, ensure_ascii=False)
    if len(shrunk_serialized) <= max_chars and isinstance(shrunk, dict):
        return shrunk, True

    preview_limit = max(32, max_chars - 64)
    return {"truncated_preview": serialized[:preview_limit] + "...[truncated]"}, True


class ToolExecutor:
    """Execute registered tools under deterministic policy, validation, and audit controls."""

    def __init__(
        self,
        registry: ToolRegistry,
        policy_engine: PolicyEngine,
        *,
        audit_repository: AuditRepository | None = None,
        approval_handler: ApprovalHandler | None = None,
        limits: ExecutionLimits | None = None,
        retry_delay_seconds: float = 0.05,
        sleep: SleepFunc = asyncio.sleep,
        approval_ttl_seconds: float = _DEFAULT_APPROVAL_TTL_SECONDS,
    ) -> None:
        self._registry = registry
        self._policy = policy_engine
        self._audit = audit_repository
        self._approval_handler: ApprovalHandler = approval_handler or DenyAllApprovalHandler()
        self._limits = limits or ExecutionLimits()
        self._retry_delay_seconds = max(0.0, retry_delay_seconds)
        self._sleep = sleep
        self._approval_ttl_seconds = max(1.0, float(approval_ttl_seconds))
        self._operations: dict[UUID, OperationSnapshot] = {}
        self._operation_order: deque[UUID] = deque()
        self._consumed_approvals: set[UUID] = set()
        self._consumed_approval_order: deque[UUID] = deque()
        self._detached_workers: set[asyncio.Task[Any]] = set()
        self._reconciliation_tasks: set[asyncio.Task[Any]] = set()

    @property
    def registry(self) -> ToolRegistry:
        """Return the tool registry backing this executor."""
        return self._registry

    @property
    def policy_engine(self) -> PolicyEngine:
        """Return the deterministic policy engine."""
        return self._policy

    @property
    def limits(self) -> ExecutionLimits:
        """Return execution bounds enforced on tool invocations."""
        return self._limits

    def get_operation_snapshot(self, invocation_id: UUID) -> OperationSnapshot | None:
        """Return the latest tracked lifecycle snapshot for an invocation, if known."""
        return self._operations.get(invocation_id)

    async def wait_for_reconciliations(self, *, timeout: float = 2.0) -> None:
        """Await any detached worker tasks and their audit reconciliation tasks."""
        deadline = time.monotonic() + max(0.05, timeout)
        while self._detached_workers or self._reconciliation_tasks:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            pending = set(self._detached_workers) | set(self._reconciliation_tasks)
            if not pending:
                break
            await asyncio.wait(pending, timeout=remaining)

    def _record_operation(
        self,
        *,
        invocation_id: UUID,
        tool_name: str,
        lifecycle_state: OperationLifecycleState,
        side_effects: bool,
        worker_active: bool = False,
        reconciled: bool = False,
        reconciled_outcome: str | None = None,
    ) -> OperationSnapshot:
        if invocation_id not in self._operations:
            self._operation_order.append(invocation_id)
            while len(self._operation_order) > _MAX_TRACKED_OPERATIONS:
                evicted = self._operation_order.popleft()
                self._operations.pop(evicted, None)
        snap = OperationSnapshot(
            invocation_id=invocation_id,
            tool_name=tool_name,
            lifecycle_state=lifecycle_state,
            side_effects=side_effects,
            worker_active=worker_active,
            reconciled=reconciled,
            reconciled_outcome=reconciled_outcome,
            updated_at=datetime.now(UTC),
        )
        self._operations[invocation_id] = snap
        return snap

    def _mark_approval_consumed(self, request_id: UUID) -> None:
        if request_id not in self._consumed_approvals:
            self._consumed_approvals.add(request_id)
            self._consumed_approval_order.append(request_id)
            while len(self._consumed_approval_order) > _MAX_CONSUMED_APPROVALS:
                evicted = self._consumed_approval_order.popleft()
                self._consumed_approvals.discard(evicted)

    def _validate_approval_decision(
        self,
        *,
        approval_req: ApprovalRequest,
        decision: ApprovalDecision,
        invocation_id: UUID,
        arguments_digest: str,
    ) -> str | None:
        """Return an error reason if an approval decision is invalid, stale, or replayed."""
        if decision.request_id != approval_req.request_id:
            return (
                "Approval decision request_id does not match the issued ApprovalRequest "
                "(possible replay or mismatched approval)."
            )
        if decision.request_id in self._consumed_approvals:
            return "Approval decision has already been consumed (replay rejected)."
        if decision.invocation_id is not None and decision.invocation_id != invocation_id:
            return "Approval decision invocation_id does not match this tool invocation."
        if decision.arguments_digest is not None and decision.arguments_digest != arguments_digest:
            return "Approval decision arguments_digest does not match validated arguments."
        if decision.decided_at < approval_req.created_at - timedelta(
            seconds=_STALE_APPROVAL_SKEW_SECONDS
        ):
            return "Approval decision is stale (decided before request creation)."
        if approval_req.expires_at is not None and datetime.now(UTC) > approval_req.expires_at:
            return "Approval decision arrived after request expiration."
        return None

    async def _write_audit(
        self,
        *,
        request: ToolInvocationRequest,
        task_id: UUID | None,
        risk_level: ToolRiskLevel,
        policy_decision: PolicyDecisionKind,
        approval_status: ApprovalStatus,
        execution_status: ToolExecutionStatus,
        arguments: dict[str, Any],
        summary: str | None = None,
        error: str | None = None,
        attempts: int = 0,
        duration_ms: int = 0,
    ) -> UUID | None:
        if self._audit is None:
            return None
        record = await self._audit.record(
            invocation_id=request.invocation_id,
            conversation_id=request.conversation_id,
            session_id=request.session_id,
            task_id=task_id,
            step_id=request.step_id,
            tool_name=request.tool_name,
            risk_level=risk_level,
            policy_decision=policy_decision,
            approval_status=approval_status,
            execution_status=execution_status,
            arguments=arguments,
            summary=summary,
            error=error,
            attempts=attempts,
            duration_ms=duration_ms,
        )
        return record.audit_id

    async def _finalize_or_write_audit(
        self,
        *,
        intent_audit_id: UUID | None,
        request: ToolInvocationRequest,
        task_id: UUID | None,
        risk_level: ToolRiskLevel,
        policy_decision: PolicyDecisionKind,
        approval_status: ApprovalStatus,
        execution_status: ToolExecutionStatus,
        arguments: dict[str, Any],
        summary: str | None = None,
        error: str | None = None,
        attempts: int = 0,
        duration_ms: int = 0,
    ) -> tuple[bool, str | None]:
        """Persist final audit outcome safely without hiding a completed action."""
        if self._audit is None:
            return True, None
        try:
            if intent_audit_id is not None:
                await self._audit.update_outcome(
                    intent_audit_id,
                    execution_status=execution_status,
                    summary=summary,
                    error=error,
                    attempts=attempts,
                    duration_ms=duration_ms,
                )
            else:
                await self._write_audit(
                    request=request,
                    task_id=task_id,
                    risk_level=risk_level,
                    policy_decision=policy_decision,
                    approval_status=approval_status,
                    execution_status=execution_status,
                    arguments=arguments,
                    summary=summary,
                    error=error,
                    attempts=attempts,
                    duration_ms=duration_ms,
                )
            return True, None
        except Exception as exc:
            warning = redact_sensitive_text(
                f"Audit persistence failed ({type(exc).__name__}: {exc}).",
                max_string_len=400,
            )
            return False, warning

    def _schedule_worker_reconciliation(
        self,
        *,
        exec_task: asyncio.Task[Any],
        invocation_id: UUID,
        tool_name: str,
        side_effects: bool,
        intent_audit_id: UUID | None,
        started_monotonic: float,
        attempts: int,
        reason_prefix: str,
    ) -> None:
        """Observe an active detached worker task so its real completion is reconciled."""
        self._detached_workers.add(exec_task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            self._detached_workers.discard(done_task)
            duration = self._elapsed_ms(started_monotonic)
            try:
                if done_task.cancelled():
                    outcome_text = f"{reason_prefix}: background worker cancelled."
                    final_state = OperationLifecycleState.CANCELLED
                    final_status = ToolExecutionStatus.CANCELLED
                else:
                    exc = done_task.exception()
                    if exc is not None:
                        safe_err = redact_sensitive_text(
                            f"{type(exc).__name__}: {exc}",
                            max_string_len=300,
                        )
                        outcome_text = (
                            f"{reason_prefix}: background worker failed after detachment "
                            f"({safe_err})."
                        )
                        final_state = OperationLifecycleState.FAILED
                        final_status = ToolExecutionStatus.FAILED
                    else:
                        outcome_text = (
                            f"{reason_prefix}: background worker completed after detachment."
                        )
                        final_state = OperationLifecycleState.SUCCEEDED
                        final_status = ToolExecutionStatus.SUCCEEDED
            except Exception:
                outcome_text = f"{reason_prefix}: background worker finished."
                final_state = OperationLifecycleState.OUTCOME_UNKNOWN
                final_status = ToolExecutionStatus.OUTCOME_UNKNOWN

            self._record_operation(
                invocation_id=invocation_id,
                tool_name=tool_name,
                lifecycle_state=final_state,
                side_effects=side_effects,
                worker_active=False,
                reconciled=True,
                reconciled_outcome=outcome_text,
            )

            if self._audit is not None and intent_audit_id is not None:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    return

                async def _persist_reconciliation() -> None:
                    try:
                        await self._audit.update_outcome(  # type: ignore[union-attr]
                            intent_audit_id,
                            execution_status=final_status,
                            summary=f"[RECONCILED] {outcome_text}",
                            error=(
                                None
                                if final_status is ToolExecutionStatus.SUCCEEDED
                                else outcome_text
                            ),
                            attempts=attempts,
                            duration_ms=duration,
                        )
                    except Exception:
                        return

                rec_task = loop.create_task(_persist_reconciliation())
                self._reconciliation_tasks.add(rec_task)
                rec_task.add_done_callback(self._reconciliation_tasks.discard)

        exec_task.add_done_callback(_on_done)

    @staticmethod
    def _elapsed_ms(started_monotonic: float) -> int:
        return max(0, int((time.monotonic() - started_monotonic) * 1000))

    async def _invoke_with_retries(
        self,
        tool: Tool,
        validated_input: Any,
        *,
        invocation_id: UUID,
        intent_audit_id: UUID | None,
        started_monotonic: float,
    ) -> tuple[
        Any,
        int,
        ToolExecutionStatus | None,
        OperationLifecycleState,
        str | None,
        bool,
    ]:
        """Run tool.execute with timeout, truthful worker-thread tracking, and safe retries."""
        metadata = tool.metadata
        timeout = min(metadata.timeout_seconds, self._limits.max_tool_timeout_seconds)
        allow_retry = (
            metadata.idempotent
            and not metadata.side_effects
            and self._limits.max_retries_per_tool_call > 0
        )
        max_attempts = (
            1 + self._limits.max_retries_per_tool_call
            if (allow_retry and metadata.retryable)
            else 1
        )

        attempts = 0
        while True:
            attempts += 1
            exec_task = asyncio.create_task(tool.execute(validated_input))
            try:
                async with asyncio.timeout(timeout):
                    raw_output = await asyncio.shield(exec_task)
                return (
                    raw_output,
                    attempts,
                    None,
                    OperationLifecycleState.SUCCEEDED,
                    None,
                    False,
                )
            except asyncio.CancelledError:
                if metadata.side_effects:
                    # Do NOT cancel exec_task for side-effectful tools: cancelling to_thread
                    # detaches from the worker without stopping it and hides its real outcome.
                    worker_still_active = not exec_task.done()
                else:
                    exec_task.cancel()
                    try:
                        await asyncio.wait({exec_task}, timeout=_CANCEL_GRACE_SECONDS)
                    except asyncio.CancelledError:
                        pass
                    worker_still_active = not exec_task.done()

                if worker_still_active:
                    self._record_operation(
                        invocation_id=invocation_id,
                        tool_name=metadata.name,
                        lifecycle_state=OperationLifecycleState.CANCEL_REQUESTED,
                        side_effects=metadata.side_effects,
                        worker_active=True,
                    )
                    self._schedule_worker_reconciliation(
                        exec_task=exec_task,
                        invocation_id=invocation_id,
                        tool_name=metadata.name,
                        side_effects=metadata.side_effects,
                        intent_audit_id=intent_audit_id,
                        started_monotonic=started_monotonic,
                        attempts=attempts,
                        reason_prefix="Cancellation requested while worker remained active",
                    )
                else:
                    self._record_operation(
                        invocation_id=invocation_id,
                        tool_name=metadata.name,
                        lifecycle_state=OperationLifecycleState.CANCELLED,
                        side_effects=metadata.side_effects,
                        worker_active=False,
                    )
                raise
            except TimeoutError:
                if metadata.side_effects:
                    # Preserve exec_task uncancelled so blocking worker threads remain observable
                    # for truthful OUTCOME_UNKNOWN reporting and post-completion reconciliation.
                    worker_still_active = not exec_task.done()
                else:
                    exec_task.cancel()
                    await asyncio.wait({exec_task}, timeout=_CANCEL_GRACE_SECONDS)
                    worker_still_active = not exec_task.done()

                if not worker_still_active and attempts < max_attempts:
                    delay = self._retry_delay_seconds * (2 ** (attempts - 1))
                    if delay > 0:
                        await self._sleep(delay)
                    continue

                if worker_still_active:
                    self._schedule_worker_reconciliation(
                        exec_task=exec_task,
                        invocation_id=invocation_id,
                        tool_name=metadata.name,
                        side_effects=metadata.side_effects,
                        intent_audit_id=intent_audit_id,
                        started_monotonic=started_monotonic,
                        attempts=attempts,
                        reason_prefix=f"Timed out after {timeout:.2f}s",
                    )
                    if metadata.side_effects:
                        return (
                            None,
                            attempts,
                            ToolExecutionStatus.OUTCOME_UNKNOWN,
                            OperationLifecycleState.OUTCOME_UNKNOWN,
                            (
                                f"Side-effectful tool '{metadata.name}' timed out after "
                                f"{timeout:.2f}s while its worker thread remained active; "
                                "operation outcome is unknown and was not retried."
                            ),
                            True,
                        )
                    return (
                        None,
                        attempts,
                        ToolExecutionStatus.TIMED_OUT,
                        OperationLifecycleState.TIMED_OUT,
                        (
                            f"Tool '{metadata.name}' timed out after {timeout:.2f}s "
                            "(background worker still finishing)."
                        ),
                        True,
                    )

                if metadata.side_effects:
                    return (
                        None,
                        attempts,
                        ToolExecutionStatus.OUTCOME_UNKNOWN,
                        OperationLifecycleState.OUTCOME_UNKNOWN,
                        (
                            f"Side-effectful tool '{metadata.name}' timed out after "
                            f"{timeout:.2f}s; side effects may have occurred."
                        ),
                        False,
                    )
                return (
                    None,
                    attempts,
                    ToolExecutionStatus.TIMED_OUT,
                    OperationLifecycleState.TIMED_OUT,
                    f"Tool '{metadata.name}' timed out after {timeout:.2f}s.",
                    False,
                )
            except ToolExecutionError as exc:
                can_retry_exc = (
                    exc.retryable
                    and allow_retry
                    and attempts < (1 + self._limits.max_retries_per_tool_call)
                )
                if can_retry_exc:
                    delay = self._retry_delay_seconds * (2 ** (attempts - 1))
                    if delay > 0:
                        await self._sleep(delay)
                    continue
                return (
                    None,
                    attempts,
                    ToolExecutionStatus.FAILED,
                    OperationLifecycleState.FAILED,
                    redact_sensitive_text(str(exc), max_string_len=600),
                    False,
                )
            except Exception as exc:
                return (
                    None,
                    attempts,
                    ToolExecutionStatus.FAILED,
                    OperationLifecycleState.FAILED,
                    redact_sensitive_text(
                        f"Tool '{metadata.name}' raised {type(exc).__name__}: {exc}",
                        max_string_len=600,
                    ),
                    False,
                )

    async def execute(
        self,
        request: ToolInvocationRequest,
        *,
        task_id: UUID | None = None,
        approval_handler: ApprovalHandler | None = None,
    ) -> ToolExecutionResult:
        """Validate, authorize, audit intent, execute, verify output, and record outcome."""
        started = time.monotonic()
        self._record_operation(
            invocation_id=request.invocation_id,
            tool_name=request.tool_name,
            lifecycle_state=OperationLifecycleState.PENDING,
            side_effects=False,
        )

        # 1. Lookup registered tool.
        try:
            tool = self._registry.get(request.tool_name)
        except ToolNotFoundError as exc:
            duration = self._elapsed_ms(started)
            safe_err = redact_sensitive_text(str(exc), max_string_len=600)
            self._record_operation(
                invocation_id=request.invocation_id,
                tool_name=request.tool_name,
                lifecycle_state=OperationLifecycleState.FAILED,
                side_effects=False,
            )
            audit_ok, audit_warn = await self._finalize_or_write_audit(
                intent_audit_id=None,
                request=request,
                task_id=task_id,
                risk_level=ToolRiskLevel.READ_ONLY,
                policy_decision=PolicyDecisionKind.DENY,
                approval_status=ApprovalStatus.NOT_REQUIRED,
                execution_status=ToolExecutionStatus.VALIDATION_ERROR,
                arguments=request.arguments,
                error=safe_err,
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=request.tool_name,
                status=ToolExecutionStatus.VALIDATION_ERROR,
                lifecycle_state=OperationLifecycleState.FAILED,
                error=safe_err,
                duration_ms=duration,
                audit_persisted=audit_ok,
                audit_warning=audit_warn,
            )

        metadata = tool.metadata

        # 2. First-pass policy check before argument coercion.
        raw_decision = self._policy.evaluate(metadata, request.arguments)
        if raw_decision.decision is PolicyDecisionKind.DENY:
            duration = self._elapsed_ms(started)
            safe_reason = redact_sensitive_text(raw_decision.reason, max_string_len=600)
            self._record_operation(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                lifecycle_state=OperationLifecycleState.FAILED,
                side_effects=metadata.side_effects,
            )
            audit_ok, audit_warn = await self._finalize_or_write_audit(
                intent_audit_id=None,
                request=request,
                task_id=task_id,
                risk_level=metadata.risk_level,
                policy_decision=PolicyDecisionKind.DENY,
                approval_status=ApprovalStatus.NOT_REQUIRED,
                execution_status=ToolExecutionStatus.DENIED,
                arguments=request.arguments,
                error=safe_reason,
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                status=ToolExecutionStatus.DENIED,
                lifecycle_state=OperationLifecycleState.FAILED,
                error=safe_reason,
                duration_ms=duration,
                audit_persisted=audit_ok,
                audit_warning=audit_warn,
            )

        # 3. Strict Pydantic input validation.
        try:
            validated_input = validate_tool_input(tool, request.arguments)
        except ToolValidationError as exc:
            duration = self._elapsed_ms(started)
            safe_err = redact_sensitive_text(str(exc), max_string_len=600)
            self._record_operation(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                lifecycle_state=OperationLifecycleState.FAILED,
                side_effects=metadata.side_effects,
            )
            audit_ok, audit_warn = await self._finalize_or_write_audit(
                intent_audit_id=None,
                request=request,
                task_id=task_id,
                risk_level=metadata.risk_level,
                policy_decision=raw_decision.decision,
                approval_status=ApprovalStatus.NOT_REQUIRED,
                execution_status=ToolExecutionStatus.VALIDATION_ERROR,
                arguments=request.arguments,
                error=safe_err,
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                status=ToolExecutionStatus.VALIDATION_ERROR,
                lifecycle_state=OperationLifecycleState.FAILED,
                error=safe_err,
                duration_ms=duration,
                audit_persisted=audit_ok,
                audit_warning=audit_warn,
            )

        self._record_operation(
            invocation_id=request.invocation_id,
            tool_name=metadata.name,
            lifecycle_state=OperationLifecycleState.VALIDATED,
            side_effects=metadata.side_effects,
        )
        validated_dict = validated_input.model_dump(mode="json")

        # 4. Second-pass policy check on validated/default-populated arguments.
        final_decision = self._policy.evaluate(metadata, validated_dict)
        if final_decision.decision is PolicyDecisionKind.DENY:
            duration = self._elapsed_ms(started)
            safe_reason = redact_sensitive_text(final_decision.reason, max_string_len=600)
            self._record_operation(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                lifecycle_state=OperationLifecycleState.FAILED,
                side_effects=metadata.side_effects,
            )
            audit_ok, audit_warn = await self._finalize_or_write_audit(
                intent_audit_id=None,
                request=request,
                task_id=task_id,
                risk_level=metadata.risk_level,
                policy_decision=PolicyDecisionKind.DENY,
                approval_status=ApprovalStatus.NOT_REQUIRED,
                execution_status=ToolExecutionStatus.DENIED,
                arguments=validated_dict,
                error=safe_reason,
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                status=ToolExecutionStatus.DENIED,
                lifecycle_state=OperationLifecycleState.FAILED,
                error=safe_reason,
                duration_ms=duration,
                audit_persisted=audit_ok,
                audit_warning=audit_warn,
            )

        self._record_operation(
            invocation_id=request.invocation_id,
            tool_name=metadata.name,
            lifecycle_state=OperationLifecycleState.AUTHORIZED,
            side_effects=metadata.side_effects,
        )

        # 5. Approval gating with exact argument-digest binding & anti-replay verification.
        approval_status = ApprovalStatus.NOT_REQUIRED
        if final_decision.decision is PolicyDecisionKind.REQUIRE_APPROVAL:
            handler = approval_handler or self._approval_handler
            args_digest = compute_arguments_digest(validated_dict)
            now_utc = datetime.now(UTC)
            approval_req = ApprovalRequest(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                risk_level=metadata.risk_level,
                reason=redact_sensitive_text(final_decision.reason, max_string_len=400),
                arguments_preview=redact_sensitive_values(validated_dict),
                arguments_digest=args_digest,
                created_at=now_utc,
                expires_at=now_utc + timedelta(seconds=self._approval_ttl_seconds),
            )
            approval_decision = await handler.request_approval(approval_req)
            integrity_error = self._validate_approval_decision(
                approval_req=approval_req,
                decision=approval_decision,
                invocation_id=request.invocation_id,
                arguments_digest=args_digest,
            )
            if integrity_error is not None or not approval_decision.approved:
                duration = self._elapsed_ms(started)
                reason = redact_sensitive_text(
                    integrity_error or approval_decision.note or final_decision.reason,
                    max_string_len=600,
                )
                self._record_operation(
                    invocation_id=request.invocation_id,
                    tool_name=metadata.name,
                    lifecycle_state=OperationLifecycleState.FAILED,
                    side_effects=metadata.side_effects,
                )
                audit_ok, audit_warn = await self._finalize_or_write_audit(
                    intent_audit_id=None,
                    request=request,
                    task_id=task_id,
                    risk_level=metadata.risk_level,
                    policy_decision=PolicyDecisionKind.REQUIRE_APPROVAL,
                    approval_status=ApprovalStatus.DENIED,
                    execution_status=ToolExecutionStatus.APPROVAL_REQUIRED,
                    arguments=validated_dict,
                    error=reason,
                    duration_ms=duration,
                )
                return ToolExecutionResult(
                    invocation_id=request.invocation_id,
                    tool_name=metadata.name,
                    status=ToolExecutionStatus.APPROVAL_REQUIRED,
                    lifecycle_state=OperationLifecycleState.FAILED,
                    error=reason,
                    duration_ms=duration,
                    audit_persisted=audit_ok,
                    audit_warning=audit_warn,
                )
            self._mark_approval_consumed(approval_decision.request_id)
            approval_status = ApprovalStatus.APPROVED
            self._record_operation(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                lifecycle_state=OperationLifecycleState.APPROVED,
                side_effects=metadata.side_effects,
            )

        # 6. Two-stage pre-action INTENT audit for protected / side-effectful operations.
        requires_intent_audit = metadata.side_effects or (
            final_decision.decision is PolicyDecisionKind.REQUIRE_APPROVAL
        )
        intent_audit_id: UUID | None = None
        if requires_intent_audit and self._audit is not None:
            try:
                intent_audit_id = await self._write_audit(
                    request=request,
                    task_id=task_id,
                    risk_level=metadata.risk_level,
                    policy_decision=final_decision.decision,
                    approval_status=approval_status,
                    execution_status=ToolExecutionStatus.RUNNING,
                    arguments=validated_dict,
                    summary=f"[INTENT] Executing authorized tool '{metadata.name}'.",
                    attempts=0,
                    duration_ms=self._elapsed_ms(started),
                )
            except Exception as exc:
                duration = self._elapsed_ms(started)
                fail_closed_err = redact_sensitive_text(
                    f"Denied execution of protected tool '{metadata.name}' because pre-action "
                    f"audit persistence failed ({type(exc).__name__}: {exc}).",
                    max_string_len=600,
                )
                self._record_operation(
                    invocation_id=request.invocation_id,
                    tool_name=metadata.name,
                    lifecycle_state=OperationLifecycleState.FAILED,
                    side_effects=metadata.side_effects,
                )
                return ToolExecutionResult(
                    invocation_id=request.invocation_id,
                    tool_name=metadata.name,
                    status=ToolExecutionStatus.DENIED,
                    lifecycle_state=OperationLifecycleState.FAILED,
                    error=fail_closed_err,
                    duration_ms=duration,
                    audit_persisted=False,
                    audit_warning=fail_closed_err,
                )

        # 7. Execute with timeout, cancellation audit, and idempotent-only bounded retries.
        self._record_operation(
            invocation_id=request.invocation_id,
            tool_name=metadata.name,
            lifecycle_state=OperationLifecycleState.RUNNING,
            side_effects=metadata.side_effects,
            worker_active=True,
        )
        try:
            (
                raw_output,
                attempts,
                failure_status,
                failure_lifecycle,
                failure_error,
                worker_still_active,
            ) = await self._invoke_with_retries(
                tool,
                validated_input,
                invocation_id=request.invocation_id,
                intent_audit_id=intent_audit_id,
                started_monotonic=started,
            )
        except asyncio.CancelledError:
            duration = self._elapsed_ms(started)
            snap = self.get_operation_snapshot(request.invocation_id)
            worker_active = snap.worker_active if snap is not None else False
            cancel_status = (
                ToolExecutionStatus.OUTCOME_UNKNOWN
                if (metadata.side_effects and worker_active)
                else ToolExecutionStatus.CANCELLED
            )
            cancel_msg = (
                f"Cancellation requested for side-effectful tool '{metadata.name}' while "
                "worker remained active; outcome is unknown."
                if (metadata.side_effects and worker_active)
                else f"Tool '{metadata.name}' execution was cancelled."
            )
            try:
                await asyncio.shield(
                    self._finalize_or_write_audit(
                        intent_audit_id=intent_audit_id,
                        request=request,
                        task_id=task_id,
                        risk_level=metadata.risk_level,
                        policy_decision=final_decision.decision,
                        approval_status=approval_status,
                        execution_status=cancel_status,
                        arguments=validated_dict,
                        error=cancel_msg,
                        attempts=1,
                        duration_ms=duration,
                    )
                )
            except Exception:
                pass
            raise

        if failure_status is not None:
            duration = self._elapsed_ms(started)
            self._record_operation(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                lifecycle_state=failure_lifecycle,
                side_effects=metadata.side_effects,
                worker_active=worker_still_active,
            )
            audit_ok, audit_warn = await self._finalize_or_write_audit(
                intent_audit_id=intent_audit_id,
                request=request,
                task_id=task_id,
                risk_level=metadata.risk_level,
                policy_decision=final_decision.decision,
                approval_status=approval_status,
                execution_status=failure_status,
                arguments=validated_dict,
                error=failure_error,
                attempts=attempts,
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                status=failure_status,
                lifecycle_state=failure_lifecycle,
                error=failure_error,
                attempts=attempts,
                duration_ms=duration,
                audit_persisted=audit_ok,
                audit_warning=audit_warn,
            )

        # 8. Strict output validation and size bounding.
        try:
            validated_output = validate_tool_output(tool, raw_output)
        except ToolResultValidationError as exc:
            duration = self._elapsed_ms(started)
            safe_err = redact_sensitive_text(str(exc), max_string_len=600)
            self._record_operation(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                lifecycle_state=OperationLifecycleState.FAILED,
                side_effects=metadata.side_effects,
            )
            audit_ok, audit_warn = await self._finalize_or_write_audit(
                intent_audit_id=intent_audit_id,
                request=request,
                task_id=task_id,
                risk_level=metadata.risk_level,
                policy_decision=final_decision.decision,
                approval_status=approval_status,
                execution_status=ToolExecutionStatus.FAILED,
                arguments=validated_dict,
                error=safe_err,
                attempts=attempts,
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                status=ToolExecutionStatus.FAILED,
                lifecycle_state=OperationLifecycleState.FAILED,
                error=safe_err,
                attempts=attempts,
                duration_ms=duration,
                audit_persisted=audit_ok,
                audit_warning=audit_warn,
            )

        output_dict = validated_output.model_dump(mode="json")
        bounded_output, truncated = _bound_output_payload(
            output_dict,
            metadata.max_output_chars,
        )
        duration = self._elapsed_ms(started)
        summary = (
            f"Tool '{metadata.name}' succeeded (truncated output)."
            if truncated
            else f"Tool '{metadata.name}' succeeded."
        )
        self._record_operation(
            invocation_id=request.invocation_id,
            tool_name=metadata.name,
            lifecycle_state=OperationLifecycleState.SUCCEEDED,
            side_effects=metadata.side_effects,
        )

        # If final audit write fails after action succeeded, report BOTH action success & warning.
        audit_ok, audit_warn = await self._finalize_or_write_audit(
            intent_audit_id=intent_audit_id,
            request=request,
            task_id=task_id,
            risk_level=metadata.risk_level,
            policy_decision=final_decision.decision,
            approval_status=approval_status,
            execution_status=ToolExecutionStatus.SUCCEEDED,
            arguments=validated_dict,
            summary=summary,
            attempts=attempts,
            duration_ms=duration,
        )
        return ToolExecutionResult(
            invocation_id=request.invocation_id,
            tool_name=metadata.name,
            status=ToolExecutionStatus.SUCCEEDED,
            lifecycle_state=OperationLifecycleState.SUCCEEDED,
            output=bounded_output,
            summary=summary,
            truncated=truncated,
            attempts=attempts,
            duration_ms=duration,
            audit_persisted=audit_ok,
            audit_warning=audit_warn,
        )
