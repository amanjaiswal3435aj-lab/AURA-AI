"""Redacted audit contracts and SQLite repository for tool execution history."""

import asyncio
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from aura.agent.policy import ApprovalStatus, PolicyDecisionKind
from aura.storage.database import DatabaseManager
from aura.storage.models import AuditRecordRow
from aura.tools.contracts import ToolExecutionStatus, ToolRiskLevel

_SENSITIVE_KEY_MARKERS = (
    "password",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "private_key",
)

_SENSITIVE_TEXT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)"
    ),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{25,}\b"),
    re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)\b(?:api[_-]?key|secret|password|passwd|access[_-]?token|token)"
        r"\s*[:=]\s*['\"]?[^\s'\",;]{4,}['\"]?"
    ),
)


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in _SENSITIVE_KEY_MARKERS)


def redact_sensitive_text(text: str, *, max_string_len: int = 400) -> str:
    """Mask secret tokens/keys inside arbitrary strings and enforce length bounds."""
    sanitized = text
    for pattern in _SENSITIVE_TEXT_PATTERNS:
        sanitized = pattern.sub("[REDACTED]", sanitized)
    if len(sanitized) > max_string_len:
        return sanitized[: max_string_len - 14] + "...[truncated]"
    return sanitized


def redact_sensitive_values(value: Any, *, max_string_len: int = 400) -> Any:
    """Recursively sanitize arguments for safe audit storage and approval previews."""
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for raw_key, item in value.items():
            key_str = str(raw_key)
            if _is_sensitive_key(key_str):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = redact_sensitive_values(
                    item,
                    max_string_len=max_string_len,
                )
        return sanitized
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_sensitive_values(item, max_string_len=max_string_len) for item in value]
    if isinstance(value, (Path, UUID)):
        return redact_sensitive_text(str(value), max_string_len=max_string_len)
    if isinstance(value, str):
        return redact_sensitive_text(value, max_string_len=max_string_len)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return redact_sensitive_text(str(value), max_string_len=max_string_len)


class AuditRecord(BaseModel):
    """Immutable persisted audit record for one tool invocation attempt."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    audit_id: UUID
    invocation_id: UUID
    conversation_id: UUID | None = None
    session_id: UUID | None = None
    task_id: UUID | None = None
    step_id: str | None = None
    tool_name: str
    risk_level: ToolRiskLevel
    policy_decision: PolicyDecisionKind
    approval_status: ApprovalStatus
    execution_status: ToolExecutionStatus
    arguments: dict[str, Any] = Field(default_factory=dict)
    summary: str | None = None
    error: str | None = None
    attempts: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def require_aware_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware.")
        return value


class AuditRepository:
    """Persist and query tool invocation audit trails via DatabaseManager."""

    def __init__(self, database: DatabaseManager) -> None:
        self._database = database

    @staticmethod
    def _to_record(row: AuditRecordRow) -> AuditRecord:
        try:
            parsed_args = json.loads(row.arguments_json)
            arguments = parsed_args if isinstance(parsed_args, dict) else {}
        except ValueError:
            arguments = {}

        return AuditRecord(
            audit_id=UUID(row.id),
            invocation_id=UUID(row.invocation_id),
            conversation_id=(
                UUID(row.conversation_id) if row.conversation_id is not None else None
            ),
            session_id=UUID(row.session_id) if row.session_id is not None else None,
            task_id=UUID(row.task_id) if row.task_id is not None else None,
            step_id=row.step_id,
            tool_name=row.tool_name,
            risk_level=ToolRiskLevel(row.risk_level),
            policy_decision=PolicyDecisionKind(row.policy_decision),
            approval_status=ApprovalStatus(row.approval_status),
            execution_status=ToolExecutionStatus(row.execution_status),
            arguments=arguments,
            summary=row.summary,
            error=row.error,
            attempts=row.attempts,
            duration_ms=row.duration_ms,
            created_at=row.created_at,
        )

    async def record(
        self,
        *,
        invocation_id: UUID,
        tool_name: str,
        risk_level: ToolRiskLevel,
        policy_decision: PolicyDecisionKind,
        approval_status: ApprovalStatus,
        execution_status: ToolExecutionStatus,
        arguments: Mapping[str, Any] | None = None,
        conversation_id: UUID | None = None,
        session_id: UUID | None = None,
        task_id: UUID | None = None,
        step_id: str | None = None,
        summary: str | None = None,
        error: str | None = None,
        attempts: int = 0,
        duration_ms: int = 0,
    ) -> AuditRecord:
        """Sanitize and persist one immutable audit trail entry."""
        audit_id = uuid4()
        sanitized_args = redact_sensitive_values(dict(arguments or {}))
        args_json = json.dumps(sanitized_args, sort_keys=True)
        safe_summary = (
            redact_sensitive_text(summary, max_string_len=1000) if summary is not None else None
        )
        safe_error = (
            redact_sensitive_text(error, max_string_len=1000) if error is not None else None
        )
        now = datetime.now(UTC)

        def _insert() -> AuditRecord:
            with self._database.session_scope() as session:
                row = AuditRecordRow(
                    id=str(audit_id),
                    invocation_id=str(invocation_id),
                    conversation_id=(str(conversation_id) if conversation_id is not None else None),
                    session_id=str(session_id) if session_id is not None else None,
                    task_id=str(task_id) if task_id is not None else None,
                    step_id=step_id,
                    tool_name=tool_name,
                    risk_level=risk_level.value,
                    policy_decision=policy_decision.value,
                    approval_status=approval_status.value,
                    execution_status=execution_status.value,
                    arguments_json=args_json,
                    summary=safe_summary,
                    error=safe_error,
                    attempts=max(0, attempts),
                    duration_ms=max(0, duration_ms),
                    created_at=now,
                )
                session.add(row)
                session.flush()
                return self._to_record(row)

        return await asyncio.to_thread(_insert)

    async def update_outcome(
        self,
        audit_id: UUID,
        *,
        execution_status: ToolExecutionStatus,
        summary: str | None = None,
        error: str | None = None,
        attempts: int = 0,
        duration_ms: int = 0,
    ) -> AuditRecord | None:
        """Finalize a pre-action INTENT audit row with its redacted terminal outcome."""
        safe_summary = (
            redact_sensitive_text(summary, max_string_len=1000) if summary is not None else None
        )
        safe_error = (
            redact_sensitive_text(error, max_string_len=1000) if error is not None else None
        )

        def _update() -> AuditRecord | None:
            with self._database.session_scope() as session:
                row = session.get(AuditRecordRow, str(audit_id))
                if row is None:
                    return None
                row.execution_status = execution_status.value
                row.summary = safe_summary
                row.error = safe_error
                row.attempts = max(0, attempts)
                row.duration_ms = max(0, duration_ms)
                session.flush()
                return self._to_record(row)

        return await asyncio.to_thread(_update)

    async def list_records(
        self,
        *,
        tool_name: str | None = None,
        conversation_id: UUID | None = None,
        session_id: UUID | None = None,
        task_id: UUID | None = None,
        execution_status: ToolExecutionStatus | None = None,
        limit: int = 100,
    ) -> tuple[AuditRecord, ...]:
        """List audit records ordered newest-first with optional filters."""
        bounded_limit = max(1, min(limit, 500))

        def _query() -> tuple[AuditRecord, ...]:
            with self._database.session_scope() as session:
                stmt = (
                    select(AuditRecordRow)
                    .order_by(AuditRecordRow.created_at.desc(), AuditRecordRow.id.asc())
                    .limit(bounded_limit)
                )
                if tool_name is not None:
                    stmt = stmt.where(AuditRecordRow.tool_name == tool_name)
                if conversation_id is not None:
                    stmt = stmt.where(AuditRecordRow.conversation_id == str(conversation_id))
                if session_id is not None:
                    stmt = stmt.where(AuditRecordRow.session_id == str(session_id))
                if task_id is not None:
                    stmt = stmt.where(AuditRecordRow.task_id == str(task_id))
                if execution_status is not None:
                    stmt = stmt.where(AuditRecordRow.execution_status == execution_status.value)
                rows = session.scalars(stmt).all()
                return tuple(self._to_record(row) for row in rows)

        return await asyncio.to_thread(_query)
