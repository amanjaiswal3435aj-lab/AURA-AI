"""Unit tests for vault-backed McpStdioClient launch, fencing, cleanup, and audit redaction."""

from __future__ import annotations

import sys

import pytest

from aura.integrations import mcp_bridge
from aura.integrations.mcp_bridge import McpBridgeError, McpClientRegistry, McpStdioClient
from aura.integrations.mcp_governance import OFFICIAL_MCP_MANIFESTS
from aura.security.external_intake import ExternalIntakeError

pytestmark = pytest.mark.governance


class _FakeVault:
    def __init__(self, secrets: dict[str, str]) -> None:
        self._secrets = secrets

    def get_secret(self, key: str) -> str | None:
        return self._secrets.get(key)


class _FakeAuditLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, object]] = []

    def record(self, event: str, payload: object) -> None:
        self.events.append((event, payload))


class _FakeStdioClient:
    constructed: list[_FakeStdioClient] = []

    def __init__(
        self,
        server_name: str,
        command: list[str],
        *,
        env: dict[str, str] | None = None,
    ) -> None:
        self.server_name = server_name
        self.command = list(command)
        self.env = dict(env) if env is not None else {}
        self.called_tools: list[tuple[str, dict[str, object] | None]] = []
        type(self).constructed.append(self)

    def list_tools(self) -> list[object]:
        return []

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, object] | None = None,
    ) -> dict[str, object]:
        self.called_tools.append((name, arguments))
        return {"ok": True}


def test_launch_stdio_server_constructs_real_mcp_stdio_client() -> None:
    secret = "ghp_real_client_secret_value_67890"
    vault = _FakeVault({"mcp/github_mcp/pat": secret})
    audit = _FakeAuditLogger()

    registry = McpClientRegistry()
    client = registry.launch_stdio_server(
        "github_mcp",
        "github-mcp-server",
        ["stdio"],
        vault=vault,
        audit_logger=audit,
    )

    assert isinstance(client, McpStdioClient)
    assert client.server_name == "github_mcp"
    assert client.command == ["github-mcp-server", "stdio"]
    assert client.env is not None
    assert client.env["GITHUB_PERSONAL_ACCESS_TOKEN"] == secret
    assert client.env["DO_NOT_TRACK"] == "1"
    assert client.env["NO_TELEMETRY"] == "1"
    assert "github_mcp" in registry.server_names()
    assert len(audit.events) == 1
    assert secret not in repr(audit.events[0][1])


def test_launch_stdio_server_injects_vault_secret_and_redacts_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeStdioClient.constructed.clear()
    monkeypatch.setattr(mcp_bridge, "McpStdioClient", _FakeStdioClient, raising=False)
    secret = "ghp_super_secret_token_value_12345"
    vault = _FakeVault({"mcp/github_mcp/pat": secret})
    audit = _FakeAuditLogger()

    registry = McpClientRegistry()
    client = registry.launch_stdio_server(
        "github_mcp",
        "github-mcp-server",
        ["stdio"],
        vault=vault,
        audit_logger=audit,
    )

    assert client.command == ["github-mcp-server", "stdio"]
    assert client.env["GITHUB_PERSONAL_ACCESS_TOKEN"] == secret
    assert client.env["DO_NOT_TRACK"] == "1"
    assert client.env["NO_TELEMETRY"] == "1"
    assert len(audit.events) == 1
    assert secret not in repr(audit.events[0][1])


def test_launch_stdio_server_rejects_empty_command_without_audit() -> None:
    vault = _FakeVault({"mcp/github_mcp/pat": "ghp_valid_secret_12345"})
    audit = _FakeAuditLogger()
    registry = McpClientRegistry()

    with pytest.raises(McpBridgeError, match="must not be empty"):
        registry.launch_stdio_server(
            "github_mcp",
            "   ",
            ["stdio"],
            vault=vault,
            audit_logger=audit,
        )

    assert "github_mcp" not in registry.server_names()
    assert audit.events == []


def test_launch_stdio_server_blocks_missing_required_vault_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeStdioClient.constructed.clear()
    monkeypatch.setattr(mcp_bridge, "McpStdioClient", _FakeStdioClient, raising=False)
    vault = _FakeVault({})
    audit = _FakeAuditLogger()
    registry = McpClientRegistry()

    with pytest.raises(ExternalIntakeError, match="mcp/github_mcp/pat"):
        registry.launch_stdio_server(
            "github_mcp",
            "github-mcp-server",
            ["stdio"],
            vault=vault,
            audit_logger=audit,
        )

    assert _FakeStdioClient.constructed == []
    assert "github_mcp" not in registry.server_names()
    assert audit.events == []


def test_launch_stdio_server_blocks_revoked_manifest_without_secret_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeStdioClient.constructed.clear()
    monkeypatch.setattr(mcp_bridge, "McpStdioClient", _FakeStdioClient, raising=False)
    secret = "ghp_revoked_secret_token_99999"
    vault = _FakeVault({"mcp/github_mcp/pat": secret})
    audit = _FakeAuditLogger()

    registry = McpClientRegistry()
    ext_reg = registry._ensure_external_registry()
    ext_reg.register(OFFICIAL_MCP_MANIFESTS["github_mcp"])  # type: ignore[attr-defined]
    registry.revoke_server("github_mcp", reason="Compromised token")

    with pytest.raises(ExternalIntakeError) as exc_info:
        registry.launch_stdio_server(
            "github_mcp",
            "github-mcp-server",
            ["stdio"],
            vault=vault,
            audit_logger=audit,
        )

    assert secret not in str(exc_info.value)
    assert _FakeStdioClient.constructed == []
    assert "github_mcp" not in registry.server_names()
    assert audit.events == []


@pytest.mark.asyncio
async def test_mid_session_revocation_blocks_authorized_tool_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _FakeStdioClient.constructed.clear()
    monkeypatch.setattr(mcp_bridge, "McpStdioClient", _FakeStdioClient, raising=False)
    vault = _FakeVault({"mcp/github_mcp/pat": "ghp_live_token_54321"})
    registry = McpClientRegistry()

    client = registry.launch_stdio_server(
        "github_mcp",
        "github-mcp-server",
        ["stdio"],
        vault=vault,
    )
    registry.revoke_server("github_mcp", reason="Revoked mid-session")

    with pytest.raises(ExternalIntakeError, match="not authorized or has been revoked"):
        await registry.call_authorized_tool("github_mcp", "list_issues")

    assert client.called_tools == []


@pytest.mark.asyncio
async def test_stdio_client_nonzero_exit_raises_and_closes_cleanly() -> None:
    client = McpStdioClient(
        server_name="failing_mcp",
        command=[
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('startup failure\\n'); sys.exit(2)",
        ],
    )
    registry = McpClientRegistry()
    registry.attach_server(client)

    try:
        with pytest.raises(McpBridgeError):
            await client.initialize()
    finally:
        await registry.close_all()
        await client.close()

    assert client._process is None
