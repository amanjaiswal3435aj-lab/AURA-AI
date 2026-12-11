"""OAuth token vault, permission policy, lifecycle, and integration manager for Phase 13."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from aura.integrations.adapters import OfficialApiHttpClient, ProviderAdapterRegistry
from aura.integrations.contracts import (
    IntegrationActionKind,
    IntegrationActionRequest,
    IntegrationAuditEntry,
    IntegrationConnectionRecord,
    IntegrationConnectionStatus,
    IntegrationExecutionResult,
    IntegrationProviderId,
    IntegrationScopePolicy,
)
from aura.integrations.repository import IntegrationRepository
from aura.integrations.vault import (
    InMemoryTokenVault,
    LocalEncryptedTokenVault,
    TokenVaultProtocol,
)
from aura.storage.database import DatabaseManager

logger = logging.getLogger(__name__)

IntegrationHandler = Callable[[IntegrationActionRequest], Awaitable[dict[str, Any]]]


class IntegrationConfig(BaseModel):
    """Validated runtime settings for Phase 13 external application integrations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled_providers: tuple[IntegrationProviderId, ...] = tuple(IntegrationProviderId)
    vault_dir: Path | None = None
    http_timeout_seconds: float = Field(default=15.0, gt=0.5, le=120.0)
    max_audit_entries: int = Field(default=500, ge=20, le=10000)
    bind_default_adapters: bool = True


DEFAULT_POLICIES: dict[IntegrationProviderId, IntegrationScopePolicy] = {
    IntegrationProviderId.GMAIL: IntegrationScopePolicy(
        provider_id=IntegrationProviderId.GMAIL,
        display_name="Gmail",
        supported_actions=(
            IntegrationActionKind.READ,
            IntegrationActionKind.DRAFT,
            IntegrationActionKind.SEND,
        ),
        read_scopes=("https://www.googleapis.com/auth/gmail.readonly",),
        draft_scopes=("https://www.googleapis.com/auth/gmail.compose",),
        send_scopes=("https://www.googleapis.com/auth/gmail.send",),
        require_approval_for_draft=False,
        require_approval_for_send=True,
        endpoint_allowlist=("https://gmail.googleapis.com/gmail/v1/",),
    ),
    IntegrationProviderId.GOOGLE_CALENDAR: IntegrationScopePolicy(
        provider_id=IntegrationProviderId.GOOGLE_CALENDAR,
        display_name="Google Calendar",
        supported_actions=(
            IntegrationActionKind.READ,
            IntegrationActionKind.CREATE,
        ),
        read_scopes=("https://www.googleapis.com/auth/calendar.readonly",),
        create_scopes=("https://www.googleapis.com/auth/calendar.events",),
        require_approval_for_create=True,
        endpoint_allowlist=("https://www.googleapis.com/calendar/v3/",),
    ),
    IntegrationProviderId.GOOGLE_CONTACTS: IntegrationScopePolicy(
        provider_id=IntegrationProviderId.GOOGLE_CONTACTS,
        display_name="Google Contacts",
        supported_actions=(IntegrationActionKind.READ,),
        read_scopes=("https://www.googleapis.com/auth/contacts.readonly",),
        endpoint_allowlist=("https://people.googleapis.com/v1/",),
    ),
    IntegrationProviderId.GOOGLE_DRIVE: IntegrationScopePolicy(
        provider_id=IntegrationProviderId.GOOGLE_DRIVE,
        display_name="Google Drive",
        supported_actions=(
            IntegrationActionKind.READ,
            IntegrationActionKind.CREATE,
        ),
        read_scopes=("https://www.googleapis.com/auth/drive.readonly",),
        create_scopes=("https://www.googleapis.com/auth/drive.file",),
        require_approval_for_create=True,
        endpoint_allowlist=("https://www.googleapis.com/drive/v3/",),
    ),
    IntegrationProviderId.MICROSOFT_OUTLOOK: IntegrationScopePolicy(
        provider_id=IntegrationProviderId.MICROSOFT_OUTLOOK,
        display_name="Microsoft Outlook",
        supported_actions=(
            IntegrationActionKind.READ,
            IntegrationActionKind.DRAFT,
            IntegrationActionKind.SEND,
        ),
        read_scopes=("Mail.Read",),
        draft_scopes=("Mail.ReadWrite",),
        send_scopes=("Mail.Send",),
        require_approval_for_draft=False,
        require_approval_for_send=True,
        endpoint_allowlist=("https://graph.microsoft.com/v1.0/me/messages",),
    ),
    IntegrationProviderId.MICROSOFT_CALENDAR: IntegrationScopePolicy(
        provider_id=IntegrationProviderId.MICROSOFT_CALENDAR,
        display_name="Microsoft Calendar",
        supported_actions=(
            IntegrationActionKind.READ,
            IntegrationActionKind.CREATE,
        ),
        read_scopes=("Calendars.Read",),
        create_scopes=("Calendars.ReadWrite",),
        require_approval_for_create=True,
        endpoint_allowlist=("https://graph.microsoft.com/v1.0/me/events",),
    ),
    IntegrationProviderId.GITHUB: IntegrationScopePolicy(
        provider_id=IntegrationProviderId.GITHUB,
        display_name="GitHub",
        supported_actions=(
            IntegrationActionKind.READ,
            IntegrationActionKind.CREATE,
        ),
        read_scopes=("repo:status", "public_repo:read"),
        create_scopes=("issues:write",),
        require_approval_for_create=True,
        endpoint_allowlist=("https://api.github.com/",),
    ),
}


class ExternalIntegrationManager:
    """Manages OAuth connections, per-action least-privilege scopes, approvals, and audits."""

    def __init__(
        self,
        policies: dict[IntegrationProviderId, IntegrationScopePolicy] | None = None,
        token_vault: TokenVaultProtocol | None = None,
        config: IntegrationConfig | None = None,
        http_client: OfficialApiHttpClient | None = None,
        db: DatabaseManager | None = None,
    ) -> None:
        self._config = config if config is not None else IntegrationConfig()
        self._repo: IntegrationRepository | None = (
            IntegrationRepository(db) if db is not None else None
        )
        self._started = False
        base_policies = dict(policies) if policies is not None else dict(DEFAULT_POLICIES)
        self._policies: dict[IntegrationProviderId, IntegrationScopePolicy] = {
            pid: pol for pid, pol in base_policies.items() if pid in self._config.enabled_providers
        }
        if token_vault is not None:
            self._vault: TokenVaultProtocol = token_vault
        elif self._config.vault_dir is not None:
            self._vault = LocalEncryptedTokenVault(self._config.vault_dir)
        else:
            self._vault = InMemoryTokenVault()

        self._connections: dict[IntegrationProviderId, IntegrationConnectionRecord] = {
            pid: IntegrationConnectionRecord(
                provider_id=pid,
                account_label="not_connected",
                status=IntegrationConnectionStatus.DISCONNECTED,
            )
            for pid in self._policies
        }
        self._handlers: dict[
            tuple[IntegrationProviderId, IntegrationActionKind], IntegrationHandler
        ] = {}
        self._audit_log: list[IntegrationAuditEntry] = []

        self._http_client: OfficialApiHttpClient | None = http_client
        if self._config.bind_default_adapters:
            if self._http_client is None:
                self._http_client = OfficialApiHttpClient(
                    timeout_seconds=self._config.http_timeout_seconds
                )
            ProviderAdapterRegistry(self._http_client).bind_all(self)

    @property
    def name(self) -> str:
        """Lifecycle component identifier."""
        return "external_integrations"

    @property
    def is_started(self) -> bool:
        """Return whether the integration service has started."""
        return self._started

    @property
    def config(self) -> IntegrationConfig:
        """Return active integration configuration."""
        return self._config

    @property
    def http_client(self) -> OfficialApiHttpClient | None:
        """Return the pooled OfficialApiHttpClient bound to this manager, if any."""
        return self._http_client

    def _load_persisted_state_sync(self) -> None:
        if self._repo is None or not self._repo.is_ready:
            return
        persisted_conns = self._repo.list_connections()
        persisted_audits = self._repo.list_audits(limit=self._config.max_audit_entries)
        self._audit_log = list(persisted_audits)
        for rec in persisted_conns:
            if rec.provider_id not in self._policies:
                continue
            if rec.status is IntegrationConnectionStatus.CONNECTED and not (
                self._vault.has_active_token(rec.token_id)
            ):
                reconciled = IntegrationConnectionRecord(
                    provider_id=rec.provider_id,
                    account_label="not_connected",
                    status=IntegrationConnectionStatus.DISCONNECTED,
                    granted_scopes=(),
                    token_id=None,
                    connected_at=rec.connected_at,
                    revoked_at=rec.revoked_at,
                    last_error="Stored OAuth token is missing or revoked in local vault.",
                )
                self._connections[rec.provider_id] = reconciled
                self._persist_connection(reconciled)
                self._record_audit(
                    provider_id=rec.provider_id,
                    operation_name="oauth_reconcile",
                    outcome="reconciled_missing_token",
                    detail="Reset connection because local vault token was absent.",
                )
                continue
            self._connections[rec.provider_id] = rec

    def _persist_connection(self, record: IntegrationConnectionRecord) -> None:
        if self._repo is None or not self._repo.is_ready:
            return
        try:
            self._repo.upsert_connection(record)
        except Exception as exc:
            logger.warning(
                "Failed to persist integration connection %s: %s",
                record.provider_id,
                exc,
            )

    async def start(self) -> None:
        """Start the external integration manager and hydrate persisted metadata."""
        if self._repo is not None and self._repo.is_ready:
            await asyncio.to_thread(self._load_persisted_state_sync)
        self._started = True

    async def stop(self) -> None:
        """Stop the external integration manager and close pooled HTTP resources."""
        if self._http_client is not None:
            await self._http_client.aclose()
        self._started = False

    def _record_audit(
        self,
        provider_id: IntegrationProviderId,
        operation_name: str,
        outcome: str,
        detail: str = "",
        action: IntegrationActionKind | None = None,
    ) -> None:
        entry = IntegrationAuditEntry(
            audit_id=f"aud-{uuid.uuid4().hex[:12]}",
            provider_id=provider_id,
            action=action,
            operation_name=operation_name[:128],
            outcome=outcome[:64],
            detail=detail[:512],
        )
        self._audit_log.append(entry)
        if len(self._audit_log) > self._config.max_audit_entries:
            self._audit_log = self._audit_log[-self._config.max_audit_entries :]
        if self._repo is not None and self._repo.is_ready:
            try:
                self._repo.append_audit(entry, max_entries=self._config.max_audit_entries)
            except Exception as exc:
                logger.warning("Failed to persist integration audit entry: %s", exc)

    def get_policy(self, provider_id: IntegrationProviderId) -> IntegrationScopePolicy:
        return self._policies[provider_id]

    def list_policies(self) -> tuple[IntegrationScopePolicy, ...]:
        return tuple(self._policies[pid] for pid in self._policies)

    def permission_matrix(self) -> dict[str, dict[str, Any]]:
        """Export documented permission model across all enabled providers."""
        matrix: dict[str, dict[str, Any]] = {}
        for pid, pol in self._policies.items():
            matrix[pid.value] = {
                "display_name": pol.display_name,
                "endpoints": list(pol.endpoint_allowlist),
                "actions": {
                    act.value: {
                        "scopes": list(pol.scopes_for_action(act)),
                        "requires_approval": pol.requires_approval(act),
                    }
                    for act in pol.supported_actions
                },
            }
        return matrix

    def get_connection(self, provider_id: IntegrationProviderId) -> IntegrationConnectionRecord:
        return self._connections[provider_id]

    def list_connections(self) -> tuple[IntegrationConnectionRecord, ...]:
        return tuple(self._connections[pid] for pid in self._connections)

    def audit_entries(self) -> tuple[IntegrationAuditEntry, ...]:
        return tuple(self._audit_log)

    def register_handler(
        self,
        provider_id: IntegrationProviderId,
        action: IntegrationActionKind,
        handler: IntegrationHandler,
    ) -> None:
        if provider_id in self._policies:
            self._handlers[(provider_id, action)] = handler

    def resolve_active_token(self, provider_id: IntegrationProviderId) -> str | None:
        """Internal helper returning the active OAuth token only when connected."""
        conn = self._connections.get(provider_id)
        if conn is None or conn.status is not IntegrationConnectionStatus.CONNECTED:
            return None
        return self._vault.get_access_token(conn.token_id)

    def connect(
        self,
        provider_id: IntegrationProviderId,
        account_label: str,
        access_token: str,
        granted_scopes: tuple[str, ...],
    ) -> IntegrationConnectionRecord:
        """Connect a provider using an OAuth token and explicit least-privilege scopes."""
        if not access_token.strip():
            raise ValueError("OAuth access token must not be empty.")
        clean_scopes = tuple(dict.fromkeys(s.strip() for s in granted_scopes if s.strip()))
        if not clean_scopes:
            raise ValueError("At least one OAuth scope must be granted.")

        policy = self.get_policy(provider_id)
        allowed_scopes = set(
            policy.read_scopes + policy.draft_scopes + policy.create_scopes + policy.send_scopes
        )
        unknown = [s for s in clean_scopes if s not in allowed_scopes]
        if unknown:
            self._record_audit(
                provider_id=provider_id,
                operation_name="oauth_connect",
                outcome="rejected_scope",
                detail=f"Disallowed scopes requested: {', '.join(unknown)}",
            )
            raise ValueError(f"Scope(s) not permitted for {provider_id.value}: {unknown}")

        prev = self._connections[provider_id]
        if prev.token_id:
            self._vault.revoke_token(prev.token_id)

        token_id = self._vault.store_token(provider_id, access_token, clean_scopes)
        record = IntegrationConnectionRecord(
            provider_id=provider_id,
            account_label=account_label.strip() or "default_account",
            status=IntegrationConnectionStatus.CONNECTED,
            granted_scopes=clean_scopes,
            token_id=token_id,
            connected_at=datetime.now(UTC),
            revoked_at=None,
            last_error=None,
        )
        self._connections[provider_id] = record
        self._persist_connection(record)
        self._record_audit(
            provider_id=provider_id,
            operation_name="oauth_connect",
            outcome="connected",
            detail=f"Account '{record.account_label}' connected with {len(clean_scopes)} scope(s).",
        )
        return record

    def disconnect_and_revoke(
        self, provider_id: IntegrationProviderId
    ) -> IntegrationConnectionRecord:
        """Revoke active OAuth token and disconnect the integration cleanly."""
        current = self._connections[provider_id]
        revoked_ok = self._vault.revoke_token(current.token_id)
        record = IntegrationConnectionRecord(
            provider_id=provider_id,
            account_label="disconnected",
            status=IntegrationConnectionStatus.REVOKED,
            granted_scopes=(),
            token_id=None,
            connected_at=current.connected_at,
            revoked_at=datetime.now(UTC),
            last_error=None,
        )
        self._connections[provider_id] = record
        self._persist_connection(record)
        self._record_audit(
            provider_id=provider_id,
            operation_name="oauth_revoke_disconnect",
            outcome="revoked",
            detail=f"Token revoked={revoked_ok}; scopes and token reference cleared.",
        )
        return record

    async def execute_action(self, request: IntegrationActionRequest) -> IntegrationExecutionResult:
        """Evaluate connection, scope, and approval gates separately per action."""
        policy = self.get_policy(request.provider_id)
        conn = self.get_connection(request.provider_id)

        if (
            conn.status is not IntegrationConnectionStatus.CONNECTED
            or not self._vault.has_active_token(conn.token_id)
        ):
            self._record_audit(
                provider_id=request.provider_id,
                action=request.action,
                operation_name=request.operation_name,
                outcome="denied_disconnected",
                detail="Integration is disconnected or token is revoked.",
            )
            return IntegrationExecutionResult(
                request_id=request.request_id,
                provider_id=request.provider_id,
                action=request.action,
                operation_name=request.operation_name,
                allowed=False,
                status="denied",
                message=f"{policy.display_name} is not connected with an active token.",
            )

        if request.action not in policy.supported_actions:
            self._record_audit(
                provider_id=request.provider_id,
                action=request.action,
                operation_name=request.operation_name,
                outcome="denied_unsupported_action",
                detail=f"Action '{request.action.value}' is not supported.",
            )
            return IntegrationExecutionResult(
                request_id=request.request_id,
                provider_id=request.provider_id,
                action=request.action,
                operation_name=request.operation_name,
                allowed=False,
                status="denied",
                message=(
                    f"Action '{request.action.value}' is not enabled for {policy.display_name}."
                ),
            )

        required_scopes = policy.scopes_for_action(request.action)
        granted = set(conn.granted_scopes)
        missing = [s for s in required_scopes if s not in granted]
        if missing:
            self._record_audit(
                provider_id=request.provider_id,
                action=request.action,
                operation_name=request.operation_name,
                outcome="denied_missing_scope",
                detail=(
                    f"Missing required scope(s) for {request.action.value}: {', '.join(missing)}"
                ),
            )
            return IntegrationExecutionResult(
                request_id=request.request_id,
                provider_id=request.provider_id,
                action=request.action,
                operation_name=request.operation_name,
                allowed=False,
                status="denied",
                message=f"Missing scope(s) for {request.action.value}: {', '.join(missing)}.",
            )

        if policy.requires_approval(request.action) and not request.approved:
            self._record_audit(
                provider_id=request.provider_id,
                action=request.action,
                operation_name=request.operation_name,
                outcome="denied_approval_required",
                detail=f"Action '{request.action.value}' requires explicit approval.",
            )
            return IntegrationExecutionResult(
                request_id=request.request_id,
                provider_id=request.provider_id,
                action=request.action,
                operation_name=request.operation_name,
                allowed=False,
                status="approval_required",
                message=(
                    f"Approval required before executing '{request.action.value}' "
                    f"on {policy.display_name}."
                ),
            )

        handler = self._handlers.get((request.provider_id, request.action))
        if handler is None:
            self._record_audit(
                provider_id=request.provider_id,
                action=request.action,
                operation_name=request.operation_name,
                outcome="allowed_no_handler",
                detail="Permission checks passed; no mock/live handler bound.",
            )
            return IntegrationExecutionResult(
                request_id=request.request_id,
                provider_id=request.provider_id,
                action=request.action,
                operation_name=request.operation_name,
                allowed=True,
                status="executed",
                message=f"Authorized {request.action.value} on {policy.display_name}.",
                data={"operation": request.operation_name, "target": request.target_resource},
            )

        payload = await handler(request)
        self._record_audit(
            provider_id=request.provider_id,
            action=request.action,
            operation_name=request.operation_name,
            outcome="executed",
            detail=f"Completed '{request.operation_name}' ({request.action.value}).",
        )
        return IntegrationExecutionResult(
            request_id=request.request_id,
            provider_id=request.provider_id,
            action=request.action,
            operation_name=request.operation_name,
            allowed=True,
            status="executed",
            message=f"Completed {request.action.value} on {policy.display_name}.",
            data=payload,
        )
