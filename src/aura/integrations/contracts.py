"""Contracts, scopes, permission gates, and audit models for Phase 13 integrations."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class IntegrationProviderId(StrEnum):
    """Supported external service providers for Phase 13."""

    GMAIL = "gmail"
    GOOGLE_CALENDAR = "google_calendar"
    GOOGLE_CONTACTS = "google_contacts"
    GOOGLE_DRIVE = "google_drive"
    MICROSOFT_OUTLOOK = "microsoft_outlook"
    MICROSOFT_CALENDAR = "microsoft_calendar"
    GITHUB = "github"


class IntegrationActionKind(StrEnum):
    """Explicit action categories; reading, drafting, creating, and sending are separated."""

    READ = "read"
    DRAFT = "draft"
    CREATE = "create"
    SEND = "send"


class IntegrationConnectionStatus(StrEnum):
    """Lifecycle status for an external integration connection."""

    DISCONNECTED = "disconnected"
    CONNECTED = "connected"
    REVOKED = "revoked"
    ERROR = "error"


class IntegrationScopePolicy(BaseModel):
    """Least-privilege scope and action rules for an external integration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_id: IntegrationProviderId
    display_name: str = Field(min_length=1, max_length=120)
    supported_actions: tuple[IntegrationActionKind, ...]
    read_scopes: tuple[str, ...] = ()
    draft_scopes: tuple[str, ...] = ()
    create_scopes: tuple[str, ...] = ()
    send_scopes: tuple[str, ...] = ()
    require_approval_for_draft: bool = False
    require_approval_for_create: bool = True
    require_approval_for_send: bool = True
    endpoint_allowlist: tuple[str, ...] = ()

    def scopes_for_action(self, action: IntegrationActionKind) -> tuple[str, ...]:
        """Return least-privilege scopes required for a single action kind."""
        if action is IntegrationActionKind.READ:
            return self.read_scopes
        if action is IntegrationActionKind.DRAFT:
            return self.draft_scopes
        if action is IntegrationActionKind.CREATE:
            return self.create_scopes
        if action is IntegrationActionKind.SEND:
            return self.send_scopes
        return ()

    def requires_approval(self, action: IntegrationActionKind) -> bool:
        """Return whether executing the action requires explicit user approval."""
        if action is IntegrationActionKind.READ:
            return False
        if action is IntegrationActionKind.DRAFT:
            return self.require_approval_for_draft
        if action is IntegrationActionKind.CREATE:
            return self.require_approval_for_create
        if action is IntegrationActionKind.SEND:
            return self.require_approval_for_send
        return True


class IntegrationConnectionRecord(BaseModel):
    """Non-secret metadata record for a connected or disconnected integration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_id: IntegrationProviderId
    account_label: str = Field(min_length=1, max_length=200)
    status: IntegrationConnectionStatus = IntegrationConnectionStatus.DISCONNECTED
    granted_scopes: tuple[str, ...] = ()
    token_id: str | None = None
    connected_at: datetime | None = None
    revoked_at: datetime | None = None
    last_error: str | None = None


class IntegrationActionRequest(BaseModel):
    """Request to execute an action against a connected external integration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str = Field(min_length=1, max_length=128)
    provider_id: IntegrationProviderId
    action: IntegrationActionKind
    operation_name: str = Field(min_length=1, max_length=128)
    target_resource: str = Field(default="", max_length=512)
    payload_summary: str = Field(default="", max_length=1000)
    approved: bool = False
    requested_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class IntegrationAuditEntry(BaseModel):
    """Redacted audit entry recording integration connection, action, or revocation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    audit_id: str = Field(min_length=1, max_length=128)
    provider_id: IntegrationProviderId
    action: IntegrationActionKind | None = None
    operation_name: str = Field(min_length=1, max_length=128)
    outcome: str = Field(min_length=1, max_length=64)
    detail: str = Field(default="", max_length=512)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))


class IntegrationExecutionResult(BaseModel):
    """Outcome returned after evaluating policy, scopes, token, and action execution."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    provider_id: IntegrationProviderId
    action: IntegrationActionKind
    operation_name: str
    allowed: bool
    status: str
    message: str
    data: dict[str, Any] = Field(default_factory=dict)
