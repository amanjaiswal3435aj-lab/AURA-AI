"""Section 12 governance tests: HTTP pooling/0007 persistence, MCP stdio, env, revocation."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from aura.integrations.adapters import OfficialApiHttpClient
from aura.integrations.contracts import (
    IntegrationActionKind,
    IntegrationConnectionRecord,
    IntegrationConnectionStatus,
    IntegrationProviderId,
    IntegrationScopePolicy,
)
from aura.integrations.extension_status import list_extension_rows, revoke_extension
from aura.integrations.mcp_bridge import McpBridgeError, McpStdioClient
from aura.integrations.mcp_env import build_mcp_stdio_env
from aura.integrations.repository import IntegrationRepository
from aura.security.external_intake import (
    AuthorizedExternalRegistry,
    ExternalIntakeError,
    ExternalLicenseStatus,
    ExternalRiskTier,
    ExternalSourceManifest,
)
from aura.storage.database import DatabaseConfig, DatabaseManager


class _StaticSecretVault:
    def __init__(self, secrets: dict[str, str]) -> None:
        self._secrets = dict(secrets)

    def get_secret(self, key: str) -> str | None:
        return self._secrets.get(key)


def _make_manifest(source_id: str) -> ExternalSourceManifest:
    return ExternalSourceManifest(
        source_id=source_id,
        display_name=source_id.replace("_", " ").title(),
        license_status=ExternalLicenseStatus.MIT,
        risk_tier=ExternalRiskTier.READ_ONLY,
        upstream_url="https://github.com/example/mcp-server",
        notes="section-12 governance test",
    )


@pytest.mark.asyncio
async def test_s12_1_http_pooling_and_0007_persistence(tmp_path: Path) -> None:
    calls = 0

    async def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"ok": True, "path": request.url.path})

    transport = httpx.MockTransport(_handler)
    policy = IntegrationScopePolicy(
        provider_id=IntegrationProviderId.GITHUB,
        display_name="GitHub",
        supported_actions=(IntegrationActionKind.READ,),
        endpoint_allowlist=("https://api.github.com/",),
    )

    client = OfficialApiHttpClient(timeout_seconds=5.0, transport=transport)
    assert client.is_client_open is False
    try:
        r1 = await client.request_json(
            method="GET",
            url="https://api.github.com/user",
            policy=policy,
            access_token="tok-1",
        )
        first_inner = client._client
        assert client.is_client_open is True
        r2 = await client.request_json(
            method="GET",
            url="https://api.github.com/repos/owner/repo",
            policy=policy,
            access_token="tok-1",
        )
        assert r1["ok"] is True and r2["ok"] is True
        assert calls == 2
        assert client._client is first_inner
    finally:
        await client.aclose()
    assert client.is_client_open is False

    # 0007 persistence round-trip across DB restart
    db_path = tmp_path / "s12_integrations.db"
    db = DatabaseManager(DatabaseConfig(db_path=db_path))
    await db.start()
    try:
        repo = IntegrationRepository(db)
        repo.upsert_connection(
            IntegrationConnectionRecord(
                provider_id=IntegrationProviderId.GITHUB,
                account_label="octocat",
                status=IntegrationConnectionStatus.CONNECTED,
                granted_scopes=("repo:read",),
                token_id="tok-ref-1",
            )
        )
        loaded = repo.list_connections()
        assert len(loaded) == 1
        assert loaded[0].account_label == "octocat"
        assert loaded[0].status is IntegrationConnectionStatus.CONNECTED
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_s12_2_mcp_stdio_lifecycle_exit_timeout_stderr_and_bad_json(
    tmp_path: Path,
) -> None:
    script = tmp_path / "fake_mcp_server.py"
    script.write_text(
        "import json\n"
        "import sys\n"
        "import time\n"
        "mode = sys.argv[1] if len(sys.argv) > 1 else 'ok'\n"
        "if mode == 'exit_nonzero':\n"
        "    sys.stderr.write('fatal startup error\\n')\n"
        "    sys.stderr.flush()\n"
        "    sys.exit(2)\n"
        "while True:\n"
        "    line = sys.stdin.readline()\n"
        "    if not line:\n"
        "        break\n"
        "    try:\n"
        "        req = json.loads(line)\n"
        "    except Exception as exc:\n"
        "        sys.stderr.write(f'stdin-parse-error: {exc}\\n')\n"
        "        sys.stderr.flush()\n"
        "        continue\n"
        "    if mode == 'heavy_stderr':\n"
        "        for i in range(400):\n"
        "            sys.stderr.write(f'stderr-burst-{i}-' + ('x' * 200) + '\\n')\n"
        "        sys.stderr.flush()\n"
        "        req_id = req.get('id', 1) if isinstance(req, dict) else 1\n"
        "        msg = json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': {'ok': True}})\n"
        "        sys.stdout.write(msg + '\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif mode == 'bad_json':\n"
        "        sys.stdout.write('not-json-payload\\n')\n"
        "        sys.stdout.flush()\n"
        "    elif mode == 'hang':\n"
        "        time.sleep(5.0)\n",
        encoding="utf-8",
    )

    # Non-zero exit / EOF
    c_exit = McpStdioClient(
        "exit_srv", [sys.executable, str(script), "exit_nonzero"], timeout_seconds=1.0
    )
    with pytest.raises(McpBridgeError):
        await c_exit.initialize()
    await c_exit.close()

    # Heavy stderr burst (no deadlock)
    c_stderr = McpStdioClient(
        "err_srv", [sys.executable, str(script), "heavy_stderr"], timeout_seconds=3.0
    )
    init_res = await c_stderr.initialize()
    assert init_res.get("ok") is True
    await c_stderr.close()

    # Invalid JSON recovery
    c_bad = McpStdioClient(
        "bad_srv", [sys.executable, str(script), "bad_json"], timeout_seconds=1.5
    )
    with pytest.raises(McpBridgeError, match="Invalid JSON-RPC"):
        await c_bad.initialize()
    await c_bad.close()

    # Timeout termination
    c_hang = McpStdioClient("hang_srv", [sys.executable, str(script), "hang"], timeout_seconds=0.6)
    with pytest.raises(McpBridgeError, match="Timed out"):
        await c_hang.initialize()
    await c_hang.close()


def test_s12_3_isolated_env_injection_and_secret_isolation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GITHUB_PERSONAL_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("CONTEXT7_API_KEY", raising=False)

    vault = _StaticSecretVault(
        {
            "mcp/github_mcp/pat": "ghp_test_secret_value_123",
            "mcp/context7_mcp/api_key": "ctx7_test_secret_456",
        }
    )
    registry = AuthorizedExternalRegistry()
    manifest_1 = _make_manifest("github_mcp")
    registry.register(manifest_1)
    if hasattr(registry, "authorize"):
        registry.authorize("github_mcp")

    env = build_mcp_stdio_env("github_mcp", vault=vault, registry=registry)
    assert env["GITHUB_PERSONAL_ACCESS_TOKEN"] == "ghp_test_secret_value_123"
    assert env["DO_NOT_TRACK"] == "1"
    assert "GITHUB_PERSONAL_ACCESS_TOKEN" not in os.environ
    assert "CONTEXT7_API_KEY" not in os.environ


def test_s12_4_revocation_detaches_server_and_blocks_mid_session() -> None:
    registry = AuthorizedExternalRegistry()
    manifest_2 = _make_manifest("github_mcp")
    registry.register(manifest_2)
    if hasattr(registry, "authorize"):
        registry.authorize("github_mcp")
    assert registry.is_authorized("github_mcp") is True

    closed_calls: list[str] = []

    class _DummyServer:
        def close(self) -> None:
            closed_calls.append("closed")

    mcp_registry = SimpleNamespace(_servers={"github_mcp": _DummyServer()})
    audit_events: list[tuple[str, dict[str, object]]] = []
    audit_logger = SimpleNamespace(
        record=lambda event, payload: audit_events.append((event, dict(payload)))
    )

    row = revoke_extension(
        "github_mcp",
        registry=registry,
        mcp_registry=mcp_registry,
        reason="Revoked from IntegrationsView",
        audit_logger=audit_logger,
    )
    assert row is not None
    assert row.authorized is False
    assert closed_calls == ["closed"]
    assert "github_mcp" not in mcp_registry._servers
    assert audit_events and audit_events[-1][0] == "external.extension.revoked"

    rows = list_extension_rows(registry)
    assert any(r.source_id == "github_mcp" and not r.authorized for r in rows)

    vault = _StaticSecretVault({"mcp/github_mcp/pat": "ghp_test_secret_value_123"})
    with pytest.raises(ExternalIntakeError, match="not authorized"):
        build_mcp_stdio_env("github_mcp", vault=vault, registry=registry)
