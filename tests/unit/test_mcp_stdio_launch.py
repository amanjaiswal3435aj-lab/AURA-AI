"""Unit tests for vault-backed McpStdioClient launch and audit log redaction."""

from __future__ import annotations

import pytest

from aura.integrations import mcp_bridge
from aura.integrations.mcp_bridge import McpClientRegistry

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
    def __init__(
        self,
        server_name: str,
        command: str,
        args: list[str],
        *,
        env: dict[str, str],
    ) -> None:
        self.server_name = server_name
        self.command = command
        self.args = args
        self.env = env


def test_launch_stdio_server_injects_vault_secret_and_redacts_audit(monkeypatch) -> None:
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

    assert client.env["GITHUB_PERSONAL_ACCESS_TOKEN"] == secret
    assert len(audit.events) == 1
    assert secret not in repr(audit.events[0][1])
