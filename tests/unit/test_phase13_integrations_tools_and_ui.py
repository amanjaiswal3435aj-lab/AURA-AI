"""Unit & UI tests for Phase 13C integration tools, IntegrationsView, and MainWindow."""

from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest
from PySide6.QtWidgets import QApplication
from tests.unit.tool_registry_constants import EXPECTED_REGISTERED_TOOL_COUNT

from aura.agent.policy import ApprovalDecision, ApprovalRequest
from aura.core.application import Application
from aura.core.config import Settings
from aura.integrations import (
    ExternalIntegrationManager,
    IntegrationConnectionStatus,
    IntegrationProviderId,
    OfficialApiHttpClient,
    ProviderAdapterRegistry,
)
from aura.tools.contracts import ToolExecutionStatus, ToolInvocationRequest
from aura.ui.widgets.integrations_view import IntegrationsView


class _ApproveAllHandler:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            approved=True,
            decided_by="test_user",
            note="Approved in Phase 13C unit test.",
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
        )


def _qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def _mock_transport() -> httpx.MockTransport:
    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "gmail.googleapis.com" in url and request.method == "GET":
            return httpx.Response(200, json={"messages": [{"id": "m-101"}]})
        if "gmail.googleapis.com" in url and "/drafts" in url:
            return httpx.Response(200, json={"id": "dr-101"})
        if "gmail.googleapis.com" in url and "/messages/send" in url:
            return httpx.Response(200, json={"id": "sent-101"})
        if "api.github.com/repos/" in url and request.method == "GET":
            return httpx.Response(200, json={"full_name": "aman/aura", "stargazers_count": 5})
        if "api.github.com/repos/" in url and url.endswith("/issues"):
            return httpx.Response(201, json={"number": 7, "title": "Phase 13C verified"})
        return httpx.Response(200, json={"ok": True})

    return httpx.MockTransport(_handler)


@pytest.mark.asyncio
async def test_phase13c_application_registers_61_tools_and_enforces_policies(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )
    app = Application(settings, logging.getLogger("test.aura.phase13c"))
    await app.start()
    try:
        names = {m.name for m in app.tool_registry.list_metadata()}
        assert len(names) == EXPECTED_REGISTERED_TOOL_COUNT
        for expected in (
            "integration_search_email",
            "integration_draft_email",
            "integration_send_email",
            "integration_read_calendar",
            "integration_create_calendar_event",
            "integration_search_contacts",
            "integration_search_drive_files",
            "integration_create_drive_file",
            "integration_github_repo_status",
            "integration_create_github_issue",
        ):
            assert expected in names

        denied_default = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="integration_search_email",
                arguments={"provider": "gmail", "query": "is:unread"},
            )
        )
        assert denied_default.status in (
            ToolExecutionStatus.DENIED,
            ToolExecutionStatus.APPROVAL_REQUIRED,
        )

        ProviderAdapterRegistry(OfficialApiHttpClient(transport=_mock_transport())).bind_all(
            app.integration_manager
        )
        app.integration_manager.connect(
            IntegrationProviderId.GMAIL,
            "aman@example.com",
            "tok-secret-abc",
            (
                "https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/gmail.compose",
                "https://www.googleapis.com/auth/gmail.send",
            ),
        )

        read_tool = app.tool_registry.get("integration_search_email")
        read_out = await read_tool.execute(
            read_tool.input_model(provider="gmail", query="is:unread")
        )
        assert read_out.allowed is True
        assert read_out.data["count"] == 1

        draft_tool = app.tool_registry.get("integration_draft_email")
        draft_out = await draft_tool.execute(
            draft_tool.input_model(
                provider="gmail",
                thread_or_subject="thread-1",
                body_text="Draft reply text",
            )
        )
        assert draft_out.allowed is True
        assert draft_out.data["sent"] is False

        unapproved = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="integration_send_email",
                arguments={
                    "provider": "gmail",
                    "recipient_or_draft_id": "peer@example.com",
                    "body_text": "Hello",
                },
            )
        )
        assert unapproved.status is ToolExecutionStatus.APPROVAL_REQUIRED

        approved = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="integration_send_email",
                arguments={
                    "provider": "gmail",
                    "recipient_or_draft_id": "peer@example.com",
                    "body_text": "Hello",
                },
            ),
            approval_handler=_ApproveAllHandler(),
        )
        assert approved.status is ToolExecutionStatus.SUCCEEDED
        assert approved.output is not None
        assert approved.output["allowed"] is True

        revoked = app.integration_manager.disconnect_and_revoke(IntegrationProviderId.GMAIL)
        assert revoked.status is IntegrationConnectionStatus.REVOKED
        after_revoke = await read_tool.execute(
            read_tool.input_model(provider="gmail", query="is:unread")
        )
        assert after_revoke.allowed is False
    finally:
        await app.shutdown()


def test_phase13c_integrations_view_displays_connections_permissions_and_revokes() -> None:
    _qapp()
    mgr = ExternalIntegrationManager()
    view = IntegrationsView()
    view.resize(1024, 680)

    view.sync_from_manager(mgr)
    assert view.connection_row_count == 7
    assert "0 / 7 connected" in view._status_label.text()

    connect_calls: list[tuple[str, str, str, str]] = []
    disconnect_calls: list[str] = []
    view.connect_requested.connect(lambda p, a, t, s: connect_calls.append((p, a, t, s)))
    view.disconnect_requested.connect(disconnect_calls.append)

    view._provider_combo.setCurrentText("github")
    view._account_input.setText("aman-gh")
    view._token_input.setText("gho_secret_token")
    view._scope_preset_combo.setCurrentText("read_only")
    view._connect_button.click()

    assert connect_calls == [("github", "aman-gh", "gho_secret_token", "read_only")]
    assert view._token_input.text() == ""

    mgr.connect(
        IntegrationProviderId.GITHUB,
        "aman-gh",
        "gho_secret_token",
        ("repo:status", "public_repo:read"),
    )
    view.sync_from_manager(mgr)
    assert "1 / 7 connected" in view._status_label.text()
    assert view.audit_row_count >= 1

    view._disconnect_button.click()
    assert disconnect_calls == ["github"]
    mgr.disconnect_and_revoke(IntegrationProviderId.GITHUB)
    view.sync_from_manager(mgr)
    assert "0 / 7 connected" in view._status_label.text()
    view.deleteLater()


def test_phase13c_main_window_wires_integrations_tab_connect_and_revoke(
    tmp_path: Path,
) -> None:
    import time

    from aura.ui import AsyncBackendBridge, MainWindow

    app_qt = _qapp()
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )
    app = Application(settings, logging.getLogger("test.aura.phase13c.mw"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge)
    try:

        def _wait_until(predicate, timeout_s: float = 5.0) -> None:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                app_qt.processEvents()
                if predicate():
                    return
                time.sleep(0.02)
            raise AssertionError("Timed out waiting for MainWindow integrations update.")

        _wait_until(lambda: bridge.is_running)
        window.select_page("integrations")
        _wait_until(lambda: window.integrations_view.connection_row_count == 7)
        assert "0 / 7 connected" in window.integrations_view._status_label.text()

        window.integrations_view._provider_combo.setCurrentText("github")
        window.integrations_view._account_input.setText("aman-gh")
        window.integrations_view._token_input.setText("gho_live_ui_token")
        window.integrations_view._scope_preset_combo.setCurrentText("read_only")
        window.integrations_view._connect_button.click()

        _wait_until(lambda: "1 / 7 connected" in window.integrations_view._status_label.text())
        assert window.integrations_view.audit_row_count >= 1

        window.integrations_view._disconnect_button.click()
        _wait_until(lambda: "0 / 7 connected" in window.integrations_view._status_label.text())
    finally:
        window.close()
        window.deleteLater()
        app_qt.processEvents()
        bridge.stop()
