"""Stage 2B (BUG-002) regression tests for SQLite persistence of external integrations."""

from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest

from aura.core.application import Application
from aura.core.config import Settings
from aura.integrations import (
    IntegrationConnectionStatus,
    IntegrationProviderId,
)


@pytest.mark.asyncio
async def test_bug002_integration_connections_and_audits_survive_restart_without_secret_leak(
    tmp_path: Path,
) -> None:
    settings1 = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
    )
    app1 = Application(settings1, logging.getLogger("test.aura.s2b.run1"))
    gmail_secret = "ya29.super-secret-gmail-oauth-token-s2b"
    github_secret = "gho_super-secret-github-oauth-token-s2b"

    await app1.start()
    try:
        gmail_policy = app1.integration_manager.get_policy(IntegrationProviderId.GMAIL)
        gh_policy = app1.integration_manager.get_policy(IntegrationProviderId.GITHUB)

        gmail_conn = app1.integration_manager.connect(
            IntegrationProviderId.GMAIL,
            "aman.gmail@example.com",
            gmail_secret,
            gmail_policy.read_scopes,
        )
        gh_conn = app1.integration_manager.connect(
            IntegrationProviderId.GITHUB,
            "aman-dev",
            github_secret,
            gh_policy.read_scopes,
        )
        assert gmail_conn.status is IntegrationConnectionStatus.CONNECTED
        assert gh_conn.status is IntegrationConnectionStatus.CONNECTED
        initial_audit_count = len(app1.integration_manager.audit_entries())
        assert initial_audit_count >= 2
    finally:
        await app1.shutdown()

    db_file = tmp_path / "aura.db"
    assert db_file.exists()
    raw_db_bytes = db_file.read_bytes()
    assert gmail_secret.encode("utf-8") not in raw_db_bytes
    assert github_secret.encode("utf-8") not in raw_db_bytes

    settings2 = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
    )
    app2 = Application(settings2, logging.getLogger("test.aura.s2b.run2"))
    await app2.start()
    try:
        reloaded_gmail = app2.integration_manager.get_connection(IntegrationProviderId.GMAIL)
        reloaded_gh = app2.integration_manager.get_connection(IntegrationProviderId.GITHUB)

        assert reloaded_gmail.status is IntegrationConnectionStatus.CONNECTED
        assert reloaded_gmail.account_label == "aman.gmail@example.com"
        assert reloaded_gmail.granted_scopes == gmail_policy.read_scopes
        assert reloaded_gmail.token_id == gmail_conn.token_id
        assert app2.integration_manager.resolve_active_token(IntegrationProviderId.GMAIL) == (
            gmail_secret
        )

        assert reloaded_gh.status is IntegrationConnectionStatus.CONNECTED
        assert reloaded_gh.account_label == "aman-dev"
        assert app2.integration_manager.resolve_active_token(IntegrationProviderId.GITHUB) == (
            github_secret
        )

        assert len(app2.integration_manager.audit_entries()) >= initial_audit_count

        revoked = app2.integration_manager.disconnect_and_revoke(IntegrationProviderId.GMAIL)
        assert revoked.status is IntegrationConnectionStatus.REVOKED
    finally:
        await app2.shutdown()

    app3 = Application(
        Settings(
            _env_file=None,
            environment="testing",
            data_dir=tmp_path,
            agent_approved_directories=(tmp_path,),
        ),
        logging.getLogger("test.aura.s2b.run3"),
    )
    await app3.start()
    try:
        after_revoke = app3.integration_manager.get_connection(IntegrationProviderId.GMAIL)
        assert after_revoke.status is IntegrationConnectionStatus.REVOKED
        assert after_revoke.token_id is None
        assert app3.integration_manager.resolve_active_token(IntegrationProviderId.GMAIL) is None
        assert any(
            e.outcome == "revoked" and e.provider_id is IntegrationProviderId.GMAIL
            for e in app3.integration_manager.audit_entries()
        )
    finally:
        await app3.shutdown()


@pytest.mark.asyncio
async def test_bug002_missing_vault_token_reconciles_connection_fail_closed_on_restart(
    tmp_path: Path,
) -> None:
    settings1 = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
    )
    app1 = Application(settings1, logging.getLogger("test.aura.s2b.reconcile1"))
    await app1.start()
    try:
        policy = app1.integration_manager.get_policy(IntegrationProviderId.GITHUB)
        app1.integration_manager.connect(
            IntegrationProviderId.GITHUB,
            "aman-dev",
            "gho_token_will_be_removed",
            policy.read_scopes,
        )
    finally:
        await app1.shutdown()

    vault_file = tmp_path / "integrations" / "tokens.vault.json"
    assert vault_file.exists()
    vault_file.unlink()

    app2 = Application(
        Settings(
            _env_file=None,
            environment="testing",
            data_dir=tmp_path,
            agent_approved_directories=(tmp_path,),
        ),
        logging.getLogger("test.aura.s2b.reconcile2"),
    )
    await app2.start()
    try:
        rec = app2.integration_manager.get_connection(IntegrationProviderId.GITHUB)
        assert rec.status is IntegrationConnectionStatus.DISCONNECTED
        assert rec.token_id is None
        assert rec.last_error is not None
        assert "vault" in rec.last_error.lower()
        audits = app2.integration_manager.audit_entries()
        assert any(e.outcome == "reconciled_missing_token" for e in audits)
    finally:
        await app2.shutdown()

    conn = sqlite3.connect(str(tmp_path / "aura.db"))
    try:
        row = conn.execute(
            "SELECT status, token_id FROM integration_connections WHERE provider_id = ?",
            ("github",),
        ).fetchone()
        assert row == ("disconnected", None)
    finally:
        conn.close()
