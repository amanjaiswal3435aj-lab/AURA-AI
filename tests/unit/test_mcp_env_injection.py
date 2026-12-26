"""Unit tests for DPAPI/vault-backed stdio MCP environment injection."""

from __future__ import annotations

import pytest

from aura.integrations.mcp_env import build_mcp_stdio_env
from aura.integrations.mcp_governance import OFFICIAL_MCP_MANIFESTS
from aura.security.external_intake import AuthorizedExternalRegistry, ExternalIntakeError

pytestmark = pytest.mark.governance


class _FakeVault:
    def __init__(self, secrets: dict[str, str]) -> None:
        self._secrets = secrets

    def get_secret(self, key: str) -> str | None:
        return self._secrets.get(key)


def test_injects_github_pat_and_context7_key_in_isolated_env() -> None:
    registry = AuthorizedExternalRegistry()
    registry.register(OFFICIAL_MCP_MANIFESTS["github_mcp"])
    registry.register(OFFICIAL_MCP_MANIFESTS["context7_mcp"])

    vault = _FakeVault(
        {
            "mcp/github_mcp/pat": "ghp_test_token_value",
            "mcp/context7_mcp/api_key": "ctx7_test_key_value",
        }
    )

    gh_env = build_mcp_stdio_env(
        "github_mcp",
        vault=vault,
        registry=registry,
        base_env={"PATH": "C:\\Windows\\System32", "SECRET_HOST_KEY": "do-not-leak"},
        extra_env={"GITHUB_PERSONAL_ACCESS_TOKEN": "override-attempt"},
    )
    assert gh_env["GITHUB_PERSONAL_ACCESS_TOKEN"] == "ghp_test_token_value"
    assert "SECRET_HOST_KEY" not in gh_env
    assert gh_env["DO_NOT_TRACK"] == "1"

    ctx_env = build_mcp_stdio_env("context7_mcp", vault=vault, registry=registry)
    assert ctx_env["CONTEXT7_API_KEY"] == "ctx7_test_key_value"


def test_blocks_injection_when_missing_required_secret_or_revoked() -> None:
    registry = AuthorizedExternalRegistry()
    registry.register(OFFICIAL_MCP_MANIFESTS["github_mcp"])
    empty_vault = _FakeVault({})

    with pytest.raises(ExternalIntakeError, match="Missing required vault secret"):
        build_mcp_stdio_env("github_mcp", vault=empty_vault, registry=registry)

    registry.revoke("github_mcp", reason="Test revoke")
    vault = _FakeVault({"mcp/github_mcp/pat": "ghp_test_token_value"})
    with pytest.raises(ExternalIntakeError, match="not authorized"):
        build_mcp_stdio_env("github_mcp", vault=vault, registry=registry)
