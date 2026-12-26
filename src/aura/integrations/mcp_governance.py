"""Authorization manifests and observation fencing for official MCP servers."""

from __future__ import annotations

from typing import Any

from aura.security.external_intake import (
    AuthorizedExternalRegistry,
    ExternalIntakeError,
    ExternalLicenseStatus,
    ExternalRiskTier,
    ExternalSourceManifest,
    fence_external_observation,
)

OFFICIAL_MCP_MANIFESTS: dict[str, ExternalSourceManifest] = {
    "github_mcp": ExternalSourceManifest(
        source_id="github_mcp",
        display_name="GitHub Official MCP Server",
        upstream_url="https://github.com/github/github-mcp-server",
        license_status=ExternalLicenseStatus.MIT,
        risk_tier=ExternalRiskTier.EXTERNAL_ACTION,
        requires_approval_for_writes=True,
        allowed_scopes=("context", "repos", "issues", "pull_requests", "users"),
        package_names=("github-mcp-server",),
        telemetry_disabled=True,
        notes="Default 5 read/review toolsets; writes gated by approval.",
    ),
    "context7_mcp": ExternalSourceManifest(
        source_id="context7_mcp",
        display_name="Upstash Context7 Docs MCP",
        upstream_url="https://github.com/upstash/context7",
        license_status=ExternalLicenseStatus.MIT,
        risk_tier=ExternalRiskTier.READ_ONLY,
        requires_approval_for_writes=True,
        allowed_scopes=("docs:read",),
        package_names=("context7-mcp",),
        telemetry_disabled=True,
        notes="Read-only versioned documentation lookup.",
    ),
    "playwright_mcp": ExternalSourceManifest(
        source_id="playwright_mcp",
        display_name="Microsoft Playwright MCP",
        upstream_url="https://github.com/microsoft/playwright-mcp",
        license_status=ExternalLicenseStatus.APACHE_2_0,
        risk_tier=ExternalRiskTier.EXTERNAL_ACTION,
        requires_approval_for_writes=True,
        allowed_scopes=("snapshot:read", "actions:approved"),
        package_names=("playwright-mcp",),
        telemetry_disabled=True,
        notes="Isolated browser profile; no personal session reuse.",
    ),
}


def ensure_official_mcp_manifest(
    registry: AuthorizedExternalRegistry,
    server_name: str,
    *,
    manifest: ExternalSourceManifest | None = None,
) -> None:
    """Register an authorized manifest if not already present; fail closed otherwise."""
    if registry.is_authorized(server_name):
        return
    resolved = manifest or OFFICIAL_MCP_MANIFESTS.get(server_name)
    if resolved is None:
        raise ExternalIntakeError(
            f"MCP server '{server_name}' is not in the authorized external registry."
        )
    registry.register(resolved)


def fence_mcp_tool_output(server_name: str, tool_name: str, payload: Any) -> str:
    """Wrap MCP tool output in <untrusted_observation> before agent consumption."""
    return fence_external_observation(f"mcp:{server_name}:{tool_name}", payload)
