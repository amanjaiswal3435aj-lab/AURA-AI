"""SQLite persistence repository for external integration connections and audit trails."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from sqlalchemy import text

from aura.integrations.contracts import (
    IntegrationActionKind,
    IntegrationAuditEntry,
    IntegrationConnectionRecord,
    IntegrationConnectionStatus,
    IntegrationProviderId,
)
from aura.storage.database import DatabaseManager


def _parse_iso_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class IntegrationRepository:
    """Persist non-secret integration connection metadata and audit entries in SQLite."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    @property
    def is_ready(self) -> bool:
        """Return whether the backing DatabaseManager is started and writable."""
        return self._db.is_started

    def upsert_connection(self, record: IntegrationConnectionRecord) -> None:
        """Insert or update one provider's connection metadata (never raw secrets)."""
        now_iso = datetime.now(UTC).isoformat()
        with self._db.session_scope() as session:
            session.execute(
                text(
                    "INSERT INTO integration_connections ("
                    "  provider_id, account_label, status, granted_scopes_json, "
                    "  token_id, connected_at, revoked_at, last_error, updated_at"
                    ") VALUES ("
                    "  :provider_id, :account_label, :status, :granted_scopes_json, "
                    "  :token_id, :connected_at, :revoked_at, :last_error, :updated_at"
                    ") ON CONFLICT(provider_id) DO UPDATE SET "
                    "  account_label = excluded.account_label, "
                    "  status = excluded.status, "
                    "  granted_scopes_json = excluded.granted_scopes_json, "
                    "  token_id = excluded.token_id, "
                    "  connected_at = excluded.connected_at, "
                    "  revoked_at = excluded.revoked_at, "
                    "  last_error = excluded.last_error, "
                    "  updated_at = excluded.updated_at"
                ),
                {
                    "provider_id": record.provider_id.value,
                    "account_label": record.account_label,
                    "status": record.status.value,
                    "granted_scopes_json": json.dumps(list(record.granted_scopes)),
                    "token_id": record.token_id,
                    "connected_at": (
                        record.connected_at.isoformat() if record.connected_at is not None else None
                    ),
                    "revoked_at": (
                        record.revoked_at.isoformat() if record.revoked_at is not None else None
                    ),
                    "last_error": record.last_error,
                    "updated_at": now_iso,
                },
            )

    def list_connections(self) -> list[IntegrationConnectionRecord]:
        """Load all persisted integration connection records."""
        with self._db.session_scope() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT provider_id, account_label, status, granted_scopes_json, "
                        "       token_id, connected_at, revoked_at, last_error "
                        "FROM integration_connections"
                    )
                )
                .mappings()
                .all()
            )

        results: list[IntegrationConnectionRecord] = []
        for row in rows:
            try:
                pid = IntegrationProviderId(row["provider_id"])
                status = IntegrationConnectionStatus(row["status"])
            except ValueError:
                continue
            raw_scopes = json.loads(row["granted_scopes_json"] or "[]")
            scopes = tuple(str(s) for s in raw_scopes) if isinstance(raw_scopes, list) else ()
            results.append(
                IntegrationConnectionRecord(
                    provider_id=pid,
                    account_label=row["account_label"],
                    status=status,
                    granted_scopes=scopes,
                    token_id=row["token_id"],
                    connected_at=_parse_iso_dt(row["connected_at"]),
                    revoked_at=_parse_iso_dt(row["revoked_at"]),
                    last_error=row["last_error"],
                )
            )
        return results

    def append_audit(self, entry: IntegrationAuditEntry, *, max_entries: int = 500) -> None:
        """Persist one redacted audit entry and prune oldest rows beyond max_entries."""
        with self._db.session_scope() as session:
            session.execute(
                text(
                    "INSERT INTO integration_audit_entries ("
                    "  id, provider_id, action, operation_name, outcome, detail, timestamp"
                    ") VALUES ("
                    "  :id, :provider_id, :action, :operation_name, :outcome, :detail, :timestamp"
                    ")"
                ),
                {
                    "id": entry.audit_id,
                    "provider_id": entry.provider_id.value,
                    "action": entry.action.value if entry.action is not None else None,
                    "operation_name": entry.operation_name,
                    "outcome": entry.outcome,
                    "detail": entry.detail,
                    "timestamp": entry.timestamp.isoformat(),
                },
            )
            session.execute(
                text(
                    "DELETE FROM integration_audit_entries "
                    "WHERE id NOT IN ("
                    "  SELECT id FROM integration_audit_entries "
                    "  ORDER BY timestamp DESC, rowid DESC LIMIT :limit"
                    ")"
                ),
                {"limit": max_entries},
            )

    def list_audits(self, *, limit: int = 500) -> list[IntegrationAuditEntry]:
        """Load the most recent audit entries in chronological order."""
        with self._db.session_scope() as session:
            rows = (
                session.execute(
                    text(
                        "SELECT id, provider_id, action, operation_name, "
                        "outcome, detail, timestamp "
                        "FROM integration_audit_entries "
                        "ORDER BY timestamp DESC, rowid DESC LIMIT :limit"
                    ),
                    {"limit": limit},
                )
                .mappings()
                .all()
            )

        entries: list[IntegrationAuditEntry] = []
        for row in reversed(rows):
            try:
                pid = IntegrationProviderId(row["provider_id"])
            except ValueError:
                continue
            action = IntegrationActionKind(row["action"]) if row["action"] else None
            ts = _parse_iso_dt(row["timestamp"]) or datetime.now(UTC)
            entries.append(
                IntegrationAuditEntry(
                    audit_id=row["id"],
                    provider_id=pid,
                    action=action,
                    operation_name=row["operation_name"],
                    outcome=row["outcome"],
                    detail=row["detail"] or "",
                    timestamp=ts,
                )
            )
        return entries
