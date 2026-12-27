"""Lightweight snapshot and 1-click revocation facade for IntegrationsView."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from aura.security.external_intake import AuthorizedExternalRegistry


@dataclass(frozen=True, slots=True)
class ExternalExtensionRow:
    """UI-safe row model representing an authorized or revoked external extension."""

    source_id: str
    display_name: str
    license_status: str
    risk_tier: str
    authorized: bool
    revocation_reason: str = ""


def _extract_manifests(registry: AuthorizedExternalRegistry) -> list[tuple[str, object]]:
    for method_name in (
        "list_manifests",
        "list_sources",
        "all_manifests",
        "registered_manifests",
    ):
        fn = getattr(registry, method_name, None)
        if callable(fn):
            items = fn()
            pairs: list[tuple[str, object]] = []
            for item in items or ():
                if isinstance(item, str):
                    pairs.append((item, None))
                elif isinstance(item, tuple) and len(item) == 2:
                    pairs.append((str(item[0]), item[1]))
                else:
                    sid = str(getattr(item, "source_id", ""))
                    if sid:
                        pairs.append((sid, item))
            if pairs:
                return pairs

    for attr_name, val in vars(registry).items():
        if (
            "manifest" not in attr_name
            and "source" not in attr_name
            and "registry" not in attr_name
            and "entri" not in attr_name
        ):
            continue
        if isinstance(val, dict):
            pairs = []
            for k, v in val.items():
                if not k:
                    continue
                manifest_obj = getattr(v, "manifest", v)
                pairs.append((str(k), manifest_obj))
            if pairs:
                return pairs
        if isinstance(val, (list, tuple, set, frozenset)):
            pairs = []
            for item in val:
                sid = item if isinstance(item, str) else str(getattr(item, "source_id", ""))
                if sid:
                    pairs.append((sid, item))
            if pairs:
                return pairs
    return []


def list_extension_rows(registry: AuthorizedExternalRegistry) -> list[ExternalExtensionRow]:
    """Return sorted UI-safe extension rows without exposing credentials or secrets."""
    rows: list[ExternalExtensionRow] = []
    revoked_map = getattr(registry, "_revoked", {})

    for source_id, manifest in _extract_manifests(registry):
        if manifest is None:
            get_fn = getattr(registry, "get_manifest", None)
            if callable(get_fn):
                manifest = get_fn(source_id)
        authorized = bool(registry.is_authorized(source_id))
        reason = ""
        if not authorized and isinstance(revoked_map, dict):
            reason = str(revoked_map.get(source_id, "") or "")
        lic = getattr(manifest, "license_status", "")
        lic_val = str(getattr(lic, "value", lic))
        risk = getattr(manifest, "risk_tier", "")
        risk_val = str(getattr(risk, "value", risk))
        rows.append(
            ExternalExtensionRow(
                source_id=source_id,
                display_name=str(getattr(manifest, "display_name", source_id)),
                license_status=lic_val,
                risk_tier=risk_val,
                authorized=authorized,
                revocation_reason=reason,
            )
        )
    return sorted(rows, key=lambda r: r.source_id)


def revoke_extension(
    source_id: str,
    *,
    registry: AuthorizedExternalRegistry,
    mcp_registry: Any | None = None,
    reason: str = "Revoked from IntegrationsView",
    audit_logger: Any | None = None,
) -> ExternalExtensionRow | None:
    """Revoke an extension, detach any live MCP server, and record an audit event."""
    registry.revoke(source_id, reason=reason)

    if mcp_registry is not None:
        servers = getattr(mcp_registry, "_servers", None)
        if isinstance(servers, dict):
            server = servers.pop(source_id, None)
            stop_fn = getattr(server, "close", None) or getattr(server, "stop", None)
            if callable(stop_fn):
                stop_fn()

    if audit_logger is not None:
        record_fn = getattr(audit_logger, "record", None)
        if callable(record_fn):
            record_fn(
                "external.extension.revoked",
                {"source_id": source_id, "reason": reason},
            )

    for row in list_extension_rows(registry):
        if row.source_id == source_id:
            return row
    return None
