"""Immutable contracts for tool metadata, invocations, specs, and results."""

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

_TOOL_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")


class ToolRiskLevel(StrEnum):
    """Ordered risk classification used by deterministic policy checks."""

    READ_ONLY = "read_only"
    LOCAL_WRITE = "local_write"
    SYSTEM_ACTION = "system_action"
    EXTERNAL_NETWORK = "external_network"
    DESTRUCTIVE = "destructive"


_RISK_ORDER: dict[ToolRiskLevel, int] = {
    ToolRiskLevel.READ_ONLY: 0,
    ToolRiskLevel.LOCAL_WRITE: 1,
    ToolRiskLevel.SYSTEM_ACTION: 2,
    ToolRiskLevel.EXTERNAL_NETWORK: 3,
    ToolRiskLevel.DESTRUCTIVE: 4,
}


def risk_level_rank(level: ToolRiskLevel) -> int:
    """Return numeric severity rank for comparing tool risk levels."""
    return _RISK_ORDER[level]


class ToolCategory(StrEnum):
    """Functional grouping for registered tools."""

    FILESYSTEM = "filesystem"
    KNOWLEDGE = "knowledge"
    SYSTEM = "system"
    WEB = "web"
    PRODUCTIVITY = "productivity"
    UTILITY = "utility"


class OperationLifecycleState(StrEnum):
    """Explicit lifecycle state of a controlled tool operation."""

    PENDING = "pending"
    VALIDATED = "validated"
    AUTHORIZED = "authorized"
    APPROVAL_REQUIRED = "approval_required"
    APPROVED = "approved"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    OUTCOME_UNKNOWN = "outcome_unknown"


class ToolExecutionStatus(StrEnum):
    """Outcome state of one tool invocation attempt."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    DENIED = "denied"
    APPROVAL_REQUIRED = "approval_required"
    CANCEL_REQUESTED = "cancel_requested"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    OUTCOME_UNKNOWN = "outcome_unknown"
    VALIDATION_ERROR = "validation_error"


class StrictToolModel(BaseModel):
    """Base Pydantic model enforcing immutability and rejecting undeclared fields."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        validate_default=True,
    )


class ToolMetadata(BaseModel):
    """Immutable declarative metadata describing a registered tool."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
        validate_default=True,
    )

    name: str = Field(min_length=2, max_length=64)
    description: str = Field(min_length=5, max_length=500)
    category: ToolCategory = ToolCategory.UTILITY
    risk_level: ToolRiskLevel = ToolRiskLevel.READ_ONLY
    side_effects: bool = False
    idempotent: bool = True
    retryable: bool = False
    timeout_seconds: float = Field(default=15.0, gt=0.0, le=300.0)
    max_output_chars: int = Field(default=16000, ge=256, le=200000)

    @field_validator("name")
    @classmethod
    def validate_tool_name(cls, value: str) -> str:
        """Require stable lowercase identifier names for tools."""
        if not _TOOL_NAME_RE.match(value):
            raise ValueError(
                "Tool name must start with a lowercase letter and contain only "
                "lowercase letters, digits, '_', '.', or '-' (2-64 chars)."
            )
        return value


class ToolSpec(BaseModel):
    """Planner-facing JSON Schema descriptor for one registered tool."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    description: str
    category: ToolCategory
    risk_level: ToolRiskLevel
    side_effects: bool
    idempotent: bool
    input_schema: dict[str, Any]
    output_schema: dict[str, Any]


class ToolInvocationRequest(BaseModel):
    """Validated request to invoke one registered tool."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    invocation_id: UUID = Field(default_factory=uuid4)
    tool_name: str = Field(min_length=2, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)
    conversation_id: UUID | None = None
    session_id: UUID | None = None
    step_id: str | None = Field(default=None, max_length=64)


class ToolExecutionResult(BaseModel):
    """Immutable validated outcome returned after tool execution or rejection."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    invocation_id: UUID
    tool_name: str
    status: ToolExecutionStatus
    lifecycle_state: OperationLifecycleState | None = None
    output: dict[str, Any] | None = None
    summary: str | None = None
    error: str | None = None
    truncated: bool = False
    attempts: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)
    audit_persisted: bool = True
    audit_warning: str | None = None


_CURRENT_EXECUTION_APPROVED: ContextVar[bool] = ContextVar(
    "aura_current_tool_execution_approved",
    default=False,
)


def is_current_execution_approved() -> bool:
    """Return True only inside a ToolExecutor invocation that passed explicit approval."""
    return _CURRENT_EXECUTION_APPROVED.get()


@contextmanager
def tool_approval_context(approved: bool) -> Iterator[None]:
    """Bind verified ToolExecutor approval state to the active async execution context."""
    token = _CURRENT_EXECUTION_APPROVED.set(bool(approved))
    try:
        yield
    finally:
        _CURRENT_EXECUTION_APPROVED.reset(token)
