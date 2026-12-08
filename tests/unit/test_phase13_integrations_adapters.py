"""Comprehensive tests for all 7 Phase 13B adapters, encrypted vault, and app wiring."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest

from aura.core.application import Application
from aura.core.config import Settings
from aura.integrations import (
    ExternalIntegrationManager,
    IntegrationActionKind,
    IntegrationActionRequest,
    IntegrationConfig,
    IntegrationConnectionStatus,
    IntegrationProviderId,
    LocalEncryptedTokenVault,
    OfficialApiHttpClient,
    validate_official_endpoint,
)


def _mock_transport() -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        assert request.headers.get("Authorization", "").startswith("Bearer ")
        if "gmail.googleapis.com" in url and request.method == "GET":
            return httpx.Response(200, json={"messages": [{"id": "m-1"}]})
        if "gmail.googleapis.com" in url and "/drafts" in url:
            return httpx.Response(200, json={"id": "draft-1"})
        if "gmail.googleapis.com" in url and "/messages/send" in url:
            return httpx.Response(200, json={"id": "sent-1"})
        if "googleapis.com/calendar/v3" in url and request.method == "GET":
            return httpx.Response(200, json={"items": [{"id": "ev-1", "summary": "Standup"}]})
        if "googleapis.com/calendar/v3" in url and request.method == "POST":
            return httpx.Response(200, json={"id": "ev-2", "summary": "Review"})
        if "people.googleapis.com" in url:
            return httpx.Response(200, json={"results": [{"person": {"resourceName": "people/1"}}]})
        if "googleapis.com/drive/v3/files" in url and request.method == "GET":
            return httpx.Response(200, json={"files": [{"id": "f-1", "name": "notes.md"}]})
        if "googleapis.com/drive/v3/files" in url and request.method == "POST":
            return httpx.Response(200, json={"id": "f-2", "name": "plan.txt"})
        if "graph.microsoft.com/v1.0/me/messages" in url and request.method == "GET":
            return httpx.Response(200, json={"value": [{"id": "om-1"}]})
        if "graph.microsoft.com/v1.0/me/messages" in url and url.endswith("/send"):
            return httpx.Response(202, content=b"")
        if "graph.microsoft.com/v1.0/me/messages" in url and request.method == "POST":
            return httpx.Response(201, json={"id": "od-1"})
        if "graph.microsoft.com/v1.0/me/events" in url and request.method == "GET":
            return httpx.Response(200, json={"value": [{"id": "oe-1"}]})
        if "graph.microsoft.com/v1.0/me/events" in url and request.method == "POST":
            return httpx.Response(201, json={"id": "oe-2"})
        if "api.github.com/repos/" in url and request.method == "GET":
            return httpx.Response(200, json={"full_name": "aman/aura", "open_issues_count": 2})
        if "api.github.com/repos/" in url and url.endswith("/issues"):
            return httpx.Response(201, json={"number": 42, "title": "Track Phase 13"})
        return httpx.Response(404, json={"error": "unhandled_mock_url"})

    return httpx.MockTransport(_handler)


@pytest.mark.asyncio
async def test_phase13b_all_7_providers_permission_models_adapters_and_safe_disconnect(
    tmp_path: Path,
) -> None:
    vault = LocalEncryptedTokenVault(tmp_path / "vault")
    http_client = OfficialApiHttpClient(transport=_mock_transport())
    mgr = ExternalIntegrationManager(token_vault=vault, http_client=http_client)

    matrix = mgr.permission_matrix()
    assert len(matrix) == 7

    for pid in IntegrationProviderId:
        policy = mgr.get_policy(pid)
        with pytest.raises(ValueError):
            mgr.connect(pid, "user@example.com", "secret-tok", ("https://evil.invalid/all",))

        all_scopes = (
            policy.read_scopes + policy.draft_scopes + policy.create_scopes + policy.send_scopes
        )
        raw_secret = f"raw-oauth-secret-{pid.value}-999"
        conn = mgr.connect(pid, "aman@example.com", raw_secret, all_scopes)
        assert conn.status is IntegrationConnectionStatus.CONNECTED
        assert raw_secret not in vault.vault_file.read_text(encoding="utf-8")

        target = "aman/aura" if pid is IntegrationProviderId.GITHUB else "primary"
        read_res = await mgr.execute_action(
            IntegrationActionRequest(
                request_id=f"read-{pid.value}",
                provider_id=pid,
                action=IntegrationActionKind.READ,
                operation_name=f"read_{pid.value}",
                target_resource=target,
            )
        )
        assert read_res.allowed is True
        assert read_res.data["provider"] == pid.value

        for write_action in (
            IntegrationActionKind.DRAFT,
            IntegrationActionKind.CREATE,
            IntegrationActionKind.SEND,
        ):
            if write_action not in policy.supported_actions:
                continue
            unapproved = await mgr.execute_action(
                IntegrationActionRequest(
                    request_id=f"unapp-{pid.value}-{write_action.value}",
                    provider_id=pid,
                    action=write_action,
                    operation_name=f"{write_action.value}_{pid.value}",
                    target_resource=target,
                    payload_summary="Test payload",
                    approved=False,
                )
            )
            if policy.requires_approval(write_action):
                assert unapproved.allowed is False
                assert unapproved.status == "approval_required"
            else:
                assert unapproved.allowed is True

            approved = await mgr.execute_action(
                IntegrationActionRequest(
                    request_id=f"app-{pid.value}-{write_action.value}",
                    provider_id=pid,
                    action=write_action,
                    operation_name=f"{write_action.value}_{pid.value}",
                    target_resource=target,
                    payload_summary="Approved payload",
                    approved=True,
                )
            )
            assert approved.allowed is True

        revoked = mgr.disconnect_and_revoke(pid)
        assert revoked.status is IntegrationConnectionStatus.REVOKED
        assert mgr.resolve_active_token(pid) is None

        denied_after = await mgr.execute_action(
            IntegrationActionRequest(
                request_id=f"post-revoke-{pid.value}",
                provider_id=pid,
                action=IntegrationActionKind.READ,
                operation_name=f"read_{pid.value}",
                target_resource=target,
            )
        )
        assert denied_after.allowed is False


def test_phase13b_official_endpoint_allowlist_blocks_insecure_and_off_origin() -> None:
    mgr = ExternalIntegrationManager(config=IntegrationConfig(bind_default_adapters=False))
    gmail_policy = mgr.get_policy(IntegrationProviderId.GMAIL)

    assert validate_official_endpoint(
        "https://gmail.googleapis.com/gmail/v1/users/me/messages",
        gmail_policy,
    ).startswith("https://gmail.googleapis.com/")

    for bad_url in (
        "http://gmail.googleapis.com/gmail/v1/users/me/messages",
        "https://evil.example.com/gmail/v1/users/me/messages",
        "https://user:pass@gmail.googleapis.com/gmail/v1/users/me/messages",
    ):
        with pytest.raises(ValueError):
            validate_official_endpoint(bad_url, gmail_policy)


@pytest.mark.asyncio
async def test_phase13b_settings_and_application_wires_integration_manager(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        integrations_http_timeout_seconds=12.5,
        integrations_max_audit_entries=250,
    )
    cfg = settings.to_integration_config()
    assert isinstance(cfg, IntegrationConfig)
    assert cfg.http_timeout_seconds == 12.5
    assert cfg.max_audit_entries == 250
    assert cfg.vault_dir == tmp_path / "integrations"

    app = Application(settings, logging.getLogger("test.aura.phase13b"))
    assert isinstance(app.integration_manager, ExternalIntegrationManager)
    assert app.integration_manager.is_started is False

    await app.start()
    try:
        assert app.integration_manager.is_started is True
        assert len(app.integration_manager.list_connections()) == 7
    finally:
        await app.shutdown()
        assert app.integration_manager.is_started is False
