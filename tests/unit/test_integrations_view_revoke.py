"""Unit tests for external extension snapshot listing and 1-click revocation."""

from __future__ import annotations

import asyncio

import pytest

from aura.integrations.extension_status import list_extension_rows, revoke_extension
from aura.integrations.mcp_bridge import McpClientRegistry, McpLocalServer
from aura.integrations.mcp_governance import OFFICIAL_MCP_MANIFESTS
from aura.security.external_intake import AuthorizedExternalRegistry, ExternalIntakeError

pytestmark = pytest.mark.governance


class _FakeAuditLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, object]] = []

    def record(self, event: str, payload: object) -> None:
        self.events.append((event, payload))


def test_list_and_revoke_extension_blocks_mcp_calls() -> None:
    ext_registry = AuthorizedExternalRegistry()
    ext_registry.register(OFFICIAL_MCP_MANIFESTS["github_mcp"])
    ext_registry.register(OFFICIAL_MCP_MANIFESTS["context7_mcp"])

    mcp_registry = McpClientRegistry()
    mcp_registry._external_registry = ext_registry  # type: ignore[attr-defined]
    server = McpLocalServer("github_mcp")
    server.register_tool("get_me", "Read user", lambda _args: "ok", requires_approval=False)
    mcp_registry.register_authorized_server(server)

    rows = list_extension_rows(ext_registry)
    assert [r.source_id for r in rows] == ["context7_mcp", "github_mcp"]
    assert all(r.authorized for r in rows)

    audit = _FakeAuditLogger()
    updated = revoke_extension(
        "github_mcp",
        registry=ext_registry,
        mcp_registry=mcp_registry,
        reason="Revoked from test",
        audit_logger=audit,
    )
    assert updated is not None
    assert updated.authorized is False
    assert "github_mcp" not in getattr(mcp_registry, "_servers", {})
    assert audit.events == [
        ("external.extension.revoked", {"source_id": "github_mcp", "reason": "Revoked from test"})
    ]

    with pytest.raises(ExternalIntakeError, match="not authorized or has been revoked"):
        asyncio.run(mcp_registry.call_authorized_tool("github_mcp", "get_me", {}))
