"""Tests for Phase 13A integration permission model, separated actions, and revocation."""

import pytest

from aura.integrations import (
    ExternalIntegrationManager,
    IntegrationActionKind,
    IntegrationActionRequest,
    IntegrationConnectionStatus,
    IntegrationProviderId,
)


@pytest.mark.asyncio
async def test_phase13a_read_draft_send_separation_and_revocation() -> None:
    mgr = ExternalIntegrationManager()

    mgr.connect(
        provider_id=IntegrationProviderId.GMAIL,
        account_label="aman@example.com",
        access_token="oauth-test-token-value",
        granted_scopes=(
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.compose",
        ),
    )
    mgr.register_handler(
        IntegrationProviderId.GMAIL,
        IntegrationActionKind.READ,
        lambda req: _async_payload({"messages": ["msg-1"]}),
    )
    mgr.register_handler(
        IntegrationProviderId.GMAIL,
        IntegrationActionKind.DRAFT,
        lambda req: _async_payload({"draft_id": "dr-1"}),
    )
    mgr.register_handler(
        IntegrationProviderId.GMAIL,
        IntegrationActionKind.SEND,
        lambda req: _async_payload({"sent_id": "s-1"}),
    )

    read_res = await mgr.execute_action(
        IntegrationActionRequest(
            request_id="r-1",
            provider_id=IntegrationProviderId.GMAIL,
            action=IntegrationActionKind.READ,
            operation_name="search_and_summarize_email",
        )
    )
    assert read_res.allowed is True

    draft_res = await mgr.execute_action(
        IntegrationActionRequest(
            request_id="r-2",
            provider_id=IntegrationProviderId.GMAIL,
            action=IntegrationActionKind.DRAFT,
            operation_name="draft_email_reply",
        )
    )
    assert draft_res.allowed is True

    send_no_scope = await mgr.execute_action(
        IntegrationActionRequest(
            request_id="r-3",
            provider_id=IntegrationProviderId.GMAIL,
            action=IntegrationActionKind.SEND,
            operation_name="send_approved_message",
            approved=True,
        )
    )
    assert send_no_scope.allowed is False

    mgr.connect(
        provider_id=IntegrationProviderId.GMAIL,
        account_label="aman@example.com",
        access_token="oauth-test-token-value-2",
        granted_scopes=(
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.compose",
            "https://www.googleapis.com/auth/gmail.send",
        ),
    )

    send_unapproved = await mgr.execute_action(
        IntegrationActionRequest(
            request_id="r-4",
            provider_id=IntegrationProviderId.GMAIL,
            action=IntegrationActionKind.SEND,
            operation_name="send_approved_message",
            approved=False,
        )
    )
    assert send_unapproved.allowed is False
    assert send_unapproved.status == "approval_required"

    send_approved = await mgr.execute_action(
        IntegrationActionRequest(
            request_id="r-5",
            provider_id=IntegrationProviderId.GMAIL,
            action=IntegrationActionKind.SEND,
            operation_name="send_approved_message",
            approved=True,
        )
    )
    assert send_approved.allowed is True

    disc = mgr.disconnect_and_revoke(IntegrationProviderId.GMAIL)
    assert disc.status is IntegrationConnectionStatus.REVOKED
    assert disc.granted_scopes == ()

    after_revoke = await mgr.execute_action(
        IntegrationActionRequest(
            request_id="r-6",
            provider_id=IntegrationProviderId.GMAIL,
            action=IntegrationActionKind.READ,
            operation_name="search_and_summarize_email",
        )
    )
    assert after_revoke.allowed is False
    assert len(mgr.audit_entries()) >= 6


async def _async_payload(d: dict) -> dict:
    return d
