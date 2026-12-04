"""Controlled tool execution lifecycle with policy, approval, retries, and auditing."""

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from aura.agent.audit import AuditRepository, redact_sensitive_values
from aura.agent.policy import (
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
    ) -> None:
        self._registry = registry
        self._policy = policy_engine
        self._audit = audit_repository
        self._approval_handler: ApprovalHandler = (
            approval_handler or DenyAllApprovalHandler()
        )
        self._limits = limits or ExecutionLimits()
        self._retry_delay_seconds = max(0.0, retry_delay_seconds)
        self._sleep = sleep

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
    ) -> None:
        if self._audit is None:
            return
        await self._audit.record(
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

    @staticmethod
    def _elapsed_ms(started_monotonic: float) -> int:
        return max(0, int((time.monotonic() - started_monotonic) * 1000))

    async def _invoke_with_retries(
        self,
        tool: Tool,
        validated_input: Any,
    ) -> tuple[Any, int, ToolExecutionStatus | None, str | None]:
        """Run tool.execute with timeout enforcement and idempotent-only bounded retries."""
        metadata = tool.metadata
        timeout = min(metadata.timeout_seconds, self._limits.max_tool_timeout_seconds)
        allow_retry = metadata.idempotent and self._limits.max_retries_per_tool_call > 0
        max_attempts = (
            1 + self._limits.max_retries_per_tool_call
            if (allow_retry and metadata.retryable)
            else 1
        )

        attempts = 0
        while True:
            attempts += 1
            try:
                async with asyncio.timeout(timeout):
                    raw_output = await tool.execute(validated_input)
                return raw_output, attempts, None, None
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                if attempts < max_attempts:
                    delay = self._retry_delay_seconds * (2 ** (attempts - 1))
                    if delay > 0:
                        await self._sleep(delay)
                    continue
                return (
                    None,
                    attempts,
                    ToolExecutionStatus.TIMED_OUT,
                    f"Tool '{metadata.name}' timed out after {timeout:.2f}s.",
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
                return None, attempts, ToolExecutionStatus.FAILED, str(exc)
            except Exception as exc:
                return (
                    None,
                    attempts,
                    ToolExecutionStatus.FAILED,
                    f"Tool '{metadata.name}' raised {type(exc).__name__}: {exc}",
                )

    async def execute(
        self,
        request: ToolInvocationRequest,
        *,
        task_id: UUID | None = None,
        approval_handler: ApprovalHandler | None = None,
    ) -> ToolExecutionResult:
        """Validate, authorize, execute, verify output, and audit one tool invocation."""
        started = time.monotonic()

        # 1. Lookup registered tool.
        try:
            tool = self._registry.get(request.tool_name)
        except ToolNotFoundError as exc:
            duration = self._elapsed_ms(started)
            await self._write_audit(
                request=request,
                task_id=task_id,
                risk_level=ToolRiskLevel.READ_ONLY,
                policy_decision=PolicyDecisionKind.DENY,
                approval_status=ApprovalStatus.NOT_REQUIRED,
                execution_status=ToolExecutionStatus.VALIDATION_ERROR,
                arguments=request.arguments,
                error=str(exc),
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=request.tool_name,
                status=ToolExecutionStatus.VALIDATION_ERROR,
                error=str(exc),
                duration_ms=duration,
            )

        metadata = tool.metadata

        # 2. First-pass policy check before argument coercion.
        raw_decision = self._policy.evaluate(metadata, request.arguments)
        if raw_decision.decision is PolicyDecisionKind.DENY:
            duration = self._elapsed_ms(started)
            await self._write_audit(
                request=request,
                task_id=task_id,
                risk_level=metadata.risk_level,
                policy_decision=PolicyDecisionKind.DENY,
                approval_status=ApprovalStatus.NOT_REQUIRED,
                execution_status=ToolExecutionStatus.DENIED,
                arguments=request.arguments,
                error=raw_decision.reason,
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                status=ToolExecutionStatus.DENIED,
                error=raw_decision.reason,
                duration_ms=duration,
            )

        # 3. Strict Pydantic input validation.
        try:
            validated_input = validate_tool_input(tool, request.arguments)
        except ToolValidationError as exc:
            duration = self._elapsed_ms(started)
            await self._write_audit(
                request=request,
                task_id=task_id,
                risk_level=metadata.risk_level,
                policy_decision=raw_decision.decision,
                approval_status=ApprovalStatus.NOT_REQUIRED,
                execution_status=ToolExecutionStatus.VALIDATION_ERROR,
                arguments=request.arguments,
                error=str(exc),
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                status=ToolExecutionStatus.VALIDATION_ERROR,
                error=str(exc),
                duration_ms=duration,
            )

        validated_dict = validated_input.model_dump(mode="json")

        # 4. Second-pass policy check on validated/default-populated arguments.
        final_decision = self._policy.evaluate(metadata, validated_dict)
        if final_decision.decision is PolicyDecisionKind.DENY:
            duration = self._elapsed_ms(started)
            await self._write_audit(
                request=request,
                task_id=task_id,
                risk_level=metadata.risk_level,
                policy_decision=PolicyDecisionKind.DENY,
                approval_status=ApprovalStatus.NOT_REQUIRED,
                execution_status=ToolExecutionStatus.DENIED,
                arguments=validated_dict,
                error=final_decision.reason,
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                status=ToolExecutionStatus.DENIED,
                error=final_decision.reason,
                duration_ms=duration,
            )

        # 5. Approval gating when required by policy.
        approval_status = ApprovalStatus.NOT_REQUIRED
        if final_decision.decision is PolicyDecisionKind.REQUIRE_APPROVAL:
            handler = approval_handler or self._approval_handler
            approval_req = ApprovalRequest(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                risk_level=metadata.risk_level,
                reason=final_decision.reason,
                arguments_preview=redact_sensitive_values(validated_dict),
            )
            approval_decision = await handler.request_approval(approval_req)
            if not approval_decision.approved:
                duration = self._elapsed_ms(started)
                reason = approval_decision.note or final_decision.reason
                await self._write_audit(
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
                    error=reason,
                    duration_ms=duration,
                )
            approval_status = ApprovalStatus.APPROVED

        # 6. Execute with timeout & idempotent-only bounded retries.
        raw_output, attempts, failure_status, failure_error = (
            await self._invoke_with_retries(tool, validated_input)
        )
        if failure_status is not None:
            duration = self._elapsed_ms(started)
            await self._write_audit(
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
                error=failure_error,
                attempts=attempts,
                duration_ms=duration,
            )

        # 7. Strict output validation and size bounding.
        try:
            validated_output = validate_tool_output(tool, raw_output)
        except ToolResultValidationError as exc:
            duration = self._elapsed_ms(started)
            await self._write_audit(
                request=request,
                task_id=task_id,
                risk_level=metadata.risk_level,
                policy_decision=final_decision.decision,
                approval_status=approval_status,
                execution_status=ToolExecutionStatus.FAILED,
                arguments=validated_dict,
                error=str(exc),
                attempts=attempts,
                duration_ms=duration,
            )
            return ToolExecutionResult(
                invocation_id=request.invocation_id,
                tool_name=metadata.name,
                status=ToolExecutionStatus.FAILED,
                error=str(exc),
                attempts=attempts,
                duration_ms=duration,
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

        await self._write_audit(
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
            output=bounded_output,
            summary=summary,
            truncated=truncated,
            attempts=attempts,
            duration_ms=duration,
        )
