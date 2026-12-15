"""Application and Settings integration tests for Phase 8 browser automation."""

import logging
from pathlib import Path

import pytest
from tests.unit.tool_registry_constants import EXPECTED_REGISTERED_TOOL_COUNT

from aura.agent import ApprovalDecision, ApprovalRequest, PolicyDecisionKind
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools import ToolExecutionStatus, ToolInvocationRequest


class _Approver:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="phase8_integration",
        )


def test_settings_parses_browser_boundaries_and_defaults_safely(tmp_path: Path) -> None:
    default_settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    default_browser = default_settings.to_browser_config()
    default_policy = default_settings.to_policy_config()

    assert default_browser.allowed_domains == frozenset()
    assert default_browser.allow_http is False
    assert default_browser.headless is True
    assert default_browser.allow_form_submission is False
    assert default_browser.allow_file_transfer is False
    assert default_policy.browser_allowed_domains == frozenset()
    assert default_policy.allow_browser_form_submission is False
    assert default_policy.allow_browser_file_transfer is False

    configured = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        browser_allowed_domains="docs.python.org; github.com, wikipedia.org",
        browser_blocked_domains="evil.github.com",
        browser_headless=False,
        browser_max_tabs=4,
        browser_allow_form_submission=True,
        browser_allow_file_transfer=True,
    )
    bcfg = configured.to_browser_config()
    pcfg = configured.to_policy_config()
    assert bcfg.allowed_domains == frozenset({"docs.python.org", "github.com", "wikipedia.org"})
    assert bcfg.blocked_domains == frozenset({"evil.github.com"})
    assert bcfg.headless is False
    assert bcfg.max_tabs == 4
    assert pcfg.browser_allowed_domains == bcfg.allowed_domains
    assert pcfg.allow_browser_form_submission is True
    assert pcfg.allow_browser_file_transfer is True


@pytest.mark.asyncio
async def test_application_wires_browser_service_12_web_tools_and_default_deny_audit(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )
    app = Application(settings, logging.getLogger("test.aura.phase8.integration"))
    await app.start()

    try:
        names = {meta.name for meta in app.tool_registry.list_metadata()}
        assert len(names) == EXPECTED_REGISTERED_TOOL_COUNT
        expected_browser_tools = {
            "browser_list_tabs",
            "browser_open_tab",
            "browser_switch_tab",
            "browser_close_tab",
            "browser_navigate",
            "browser_search",
            "browser_extract_text",
            "browser_summarize_page",
            "browser_fill_form",
            "browser_download_file",
            "browser_upload_file",
            "browser_research",
        }
        assert expected_browser_tools <= names

        # Browser starts strictly lazily
        assert app.browser_manager.is_browser_running is False

        # Read-only browser_list_tabs works immediately without spawning Chromium
        tabs_res = await app.tool_executor.execute(
            ToolInvocationRequest(tool_name="browser_list_tabs", arguments={})
        )
        assert tabs_res.status is ToolExecutionStatus.SUCCEEDED
        assert tabs_res.output is not None
        assert tabs_res.output["browser_running"] is False

        # Default-deny blocks unconfigured web navigation, form submission, and download
        approver = _Approver()
        nav_denied = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="browser_navigate",
                arguments={"url": "https://docs.python.org/3/"},
            ),
            approval_handler=approver,
        )
        assert nav_denied.status is ToolExecutionStatus.DENIED

        ssrf_denied = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="browser_navigate",
                arguments={"url": "http://127.0.0.1:11434/api/tags"},
            ),
            approval_handler=approver,
        )
        assert ssrf_denied.status is ToolExecutionStatus.DENIED

        form_denied = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="browser_fill_form",
                arguments={"fields": {"#q": "hello"}},
            ),
            approval_handler=approver,
        )
        assert form_denied.status is ToolExecutionStatus.DENIED

        # Policy preview for configured allowlist confirms approval gate
        nav_meta = app.tool_registry.get("browser_navigate").metadata
        decision = app.policy_engine.evaluate(
            nav_meta,
            {"url": "https://docs.python.org/3/"},
        )
        assert decision.decision is PolicyDecisionKind.DENY

        # All 4 tool calls were durably persisted to SQLite AuditRepository
        audits = await app.audit_repository.list_records(limit=20)
        assert len(audits) == 4
    finally:
        await app.shutdown()
