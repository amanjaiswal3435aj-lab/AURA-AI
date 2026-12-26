"""Authorized external-source governance, license gating, and observation fencing."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

_FENCE_BREAKOUT_RE = re.compile(
    r"</?\s*(untrusted_observation|external_content|runtime_policy|"
    r"system_instructions|tool_results)\b[^>]*>",
    re.IGNORECASE,
)


class ExternalLicenseStatus(StrEnum):
    """License classification for external dependencies, MCP servers, and APIs."""

    MIT = "MIT"
    APACHE_2_0 = "Apache-2.0"
    BSD_3_CLAUSE = "BSD-3-Clause"
    BSD_2_CLAUSE = "BSD-2-Clause"
    ISC = "ISC"
    PSF_2_0 = "PSF-2.0"
    UNLICENSE = "Unlicense"
    OFFICIAL_API_TOS = "Official-API-ToS"
    BLOCKED_COPYLEFT = "Blocked-Copyleft"
    BLOCKED_SOURCE_AVAILABLE = "Blocked-Source-Available"
    UNKNOWN = "Unknown"


ALLOWED_EXTERNAL_LICENSES: frozenset[ExternalLicenseStatus] = frozenset(
    {
        ExternalLicenseStatus.MIT,
        ExternalLicenseStatus.APACHE_2_0,
        ExternalLicenseStatus.BSD_3_CLAUSE,
        ExternalLicenseStatus.BSD_2_CLAUSE,
        ExternalLicenseStatus.ISC,
        ExternalLicenseStatus.PSF_2_0,
        ExternalLicenseStatus.UNLICENSE,
        ExternalLicenseStatus.OFFICIAL_API_TOS,
    }
)

BLOCKED_PACKAGE_NAMES: frozenset[str] = frozenset(
    {
        "pymupdf",
        "fitz",
        "frontend",
        "skyvern",
        "n8n",
    }
)


class ExternalRiskTier(StrEnum):
    """Risk classification mapped onto AURA PolicyEngine approval boundaries."""

    READ_ONLY = "read_only"
    LOCAL_WRITE = "local_write"
    EXTERNAL_ACTION = "external_action"


class ExternalIntakeError(ValueError):
    """Raised when an external source violates legal or runtime security policy."""


class ExternalSourceManifest(BaseModel):
    """Immutable authorization record for an external package, MCP server, or API."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    source_id: str = Field(min_length=2, max_length=64, pattern=r"^[a-z0-9][a-z0-9_.-]*$")
    display_name: str = Field(min_length=2, max_length=120)
    upstream_url: str = Field(min_length=8, max_length=300)
    license_status: ExternalLicenseStatus
    risk_tier: ExternalRiskTier = ExternalRiskTier.READ_ONLY
    requires_approval_for_writes: bool = True
    allowed_scopes: tuple[str, ...] = ()
    pinned_version: str | None = Field(default=None, max_length=64)
    package_names: tuple[str, ...] = ()
    telemetry_disabled: bool = True
    notes: str = Field(default="", max_length=400)


class AuthorizedExternalEntry(BaseModel):
    """Runtime registration state for an approved external feature."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    manifest: ExternalSourceManifest
    enabled: bool = True
    revoked: bool = False
    registered_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    revoked_reason: str | None = None


def validate_external_manifest(manifest: ExternalSourceManifest) -> None:
    """Fail closed if an external source violates license, package, or approval policy."""
    if manifest.license_status not in ALLOWED_EXTERNAL_LICENSES:
        raise ExternalIntakeError(
            f"External source '{manifest.source_id}' has disallowed license "
            f"'{manifest.license_status.value}'."
        )

    for pkg in manifest.package_names:
        normalized = pkg.strip().lower().replace("_", "-")
        if normalized in BLOCKED_PACKAGE_NAMES:
            raise ExternalIntakeError(
                f"External source '{manifest.source_id}' references blocked package '{pkg}'."
            )

    if not manifest.upstream_url.startswith("https://"):
        raise ExternalIntakeError(
            f"External source '{manifest.source_id}' must declare an HTTPS upstream URL."
        )

    if (
        manifest.risk_tier in {ExternalRiskTier.LOCAL_WRITE, ExternalRiskTier.EXTERNAL_ACTION}
        and not manifest.requires_approval_for_writes
    ):
        raise ExternalIntakeError(
            f"Mutating external source '{manifest.source_id}' must require approval for writes."
        )

    if not manifest.telemetry_disabled:
        raise ExternalIntakeError(
            f"External source '{manifest.source_id}' must disable outbound telemetry by default."
        )


def fence_external_observation(
    source_id: str,
    payload: Any,
    *,
    max_chars: int = 4000,
) -> str:
    """Wrap untrusted external tool/API output in breakout-proof XML fencing."""
    safe_source = re.sub(r"[^a-zA-Z0-9_.-]", "_", source_id.strip() or "external")
    raw = payload if isinstance(payload, str) else str(payload)
    cleaned = _FENCE_BREAKOUT_RE.sub("[escaped-tag]", raw.replace("\r\n", "\n")).strip()
    truncated = False
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip() + "\n...[truncated]"
        truncated = True
    trunc_attr = ' truncated="true"' if truncated else ""
    return (
        f'<untrusted_observation source="{safe_source}" '
        f'trust="external_untrusted"{trunc_attr}>\n'
        f"{cleaned}\n"
        "</untrusted_observation>"
    )


class AuthorizedExternalRegistry:
    """In-process registry enforcing allowlisting and instant revocation for external sources."""

    def __init__(self) -> None:
        self._entries: dict[str, AuthorizedExternalEntry] = {}

    def register(self, manifest: ExternalSourceManifest) -> AuthorizedExternalEntry:
        """Validate and register an authorized external source."""
        validate_external_manifest(manifest)
        if manifest.source_id in self._entries:
            raise ExternalIntakeError(
                f"External source '{manifest.source_id}' is already registered."
            )
        entry = AuthorizedExternalEntry(manifest=manifest)
        self._entries[manifest.source_id] = entry
        return entry

    def is_authorized(self, source_id: str) -> bool:
        """Return True only when the source is registered, enabled, and not revoked."""
        entry = self._entries.get(source_id)
        return bool(entry is not None and entry.enabled and not entry.revoked)

    def revoke(self, source_id: str, *, reason: str = "User revoked") -> AuthorizedExternalEntry:
        """Immediately revoke an external source so further calls fail closed."""
        entry = self._entries.get(source_id)
        if entry is None:
            raise ExternalIntakeError(f"Unknown external source '{source_id}'.")
        updated = entry.model_copy(
            update={"enabled": False, "revoked": True, "revoked_reason": reason}
        )
        self._entries[source_id] = updated
        return updated

    def list_entries(self) -> tuple[AuthorizedExternalEntry, ...]:
        """Return all registered external entries ordered by source_id."""
        return tuple(self._entries[k] for k in sorted(self._entries))
