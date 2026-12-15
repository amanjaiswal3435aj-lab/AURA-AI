"""Stage 3 (TEST-001 & PERF-001) 72-tool policy matrix and pooled httpx lifecycle tests."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from tests.unit.tool_registry_constants import EXPECTED_REGISTERED_TOOL_COUNT

from aura.agent.policy import PolicyDecisionKind
from aura.core.application import Application
from aura.core.config import Settings
from aura.integrations import (
    ExternalIntegrationManager,
    IntegrationActionKind,
    IntegrationActionRequest,
    IntegrationProviderId,
    OfficialApiHttpClient,
)
from aura.tools.contracts import (
    ToolCategory,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolRiskLevel,
)

_FORBIDDEN_APPROVAL_FIELDS = frozenset(
    {
        "approved",
        "authorized",
        "is_approved",
        "auto_approve",
        "bypass_policy",
        "force_approve",
    }
)

_ALWAYS_GATED_READ_ONLY_TOOLS = frozenset(
    {
        "read_clipboard",
        "multimodal_analyze_screenshot",
        "multimodal_voice_image_workflow",
    }
)

_PATH_KEYS = frozenset(
    {
        "path",
        "file_path",
        "filepath",
        "directory",
        "dir_path",
        "root",
        "root_dir",
        "target_path",
        "source_path",
        "destination",
        "destination_path",
        "output_path",
        "archive_path",
        "extract_to",
        "new_path",
        "screenshot_path",
        "pdf_path",
        "root_path",
        "path_prefix",
    }
)


def _sample_args_for_schema(
    properties: dict[str, Any],
    *,
    sample_path: str,
) -> dict[str, Any]:
    """Synthesize deterministic arguments containing path keys for policy matrix evaluation."""
    args: dict[str, Any] = {}
    for key in properties:
        if key in _PATH_KEYS:
            args[key] = sample_path
        elif key == "is_screenshot":
            args[key] = True
        elif key in ("url", "start_url", "target_url", "search_url"):
            args[key] = "https://example.com"
        elif key == "urls":
            args[key] = ["https://example.com"]
    return args


@pytest.mark.asyncio
async def test_test001_all_72_tools_enforce_strict_schemas_and_fail_closed_policy_matrix(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    approved.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    approved_file = str(approved / "sample.txt")
    outside_file = str(outside / "secret.txt")

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.s3.test001.matrix"))
    await app.start()
    try:
        specs = app.tool_registry.list_specs()
        assert len(specs) == EXPECTED_REGISTERED_TOOL_COUNT

        for spec in specs:
            schema = spec.input_schema
            props = schema.get("properties", {})

            assert schema.get("additionalProperties") is False, (
                f"Tool '{spec.name}' must enforce extra='forbid' (additionalProperties=False)."
            )

            overlap = set(props.keys()) & _FORBIDDEN_APPROVAL_FIELDS
            assert not overlap, f"Tool '{spec.name}' exposes forbidden fields: {overlap}"

            meta = app.tool_registry.get(spec.name).metadata
            sample_args = _sample_args_for_schema(props, sample_path=approved_file)
            decision = app.policy_engine.evaluate(meta, sample_args)

            must_gate = (
                meta.side_effects
                or meta.risk_level is not ToolRiskLevel.READ_ONLY
                or meta.name in _ALWAYS_GATED_READ_ONLY_TOOLS
            )
            if must_gate:
                assert decision.decision in (
                    PolicyDecisionKind.REQUIRE_APPROVAL,
                    PolicyDecisionKind.DENY,
                ), (
                    f"Tool '{meta.name}' (risk={meta.risk_level}, side_effects={meta.side_effects})"
                    f" unexpectedly received {decision.decision}."
                )
            else:
                assert decision.decision is PolicyDecisionKind.ALLOW, (
                    f"Read-only tool '{meta.name}' unexpectedly received {decision.decision}: "
                    f"{decision.reason}"
                )

            has_path_prop = bool(set(props.keys()) & _PATH_KEYS)
            if has_path_prop and meta.category in (
                ToolCategory.FILESYSTEM,
                ToolCategory.SYSTEM,
                ToolCategory.KNOWLEDGE,
                ToolCategory.PRODUCTIVITY,
            ):
                if (
                    meta.category is ToolCategory.PRODUCTIVITY
                    and meta.name != "multimodal_voice_image_workflow"
                ):
                    continue
                outside_args = _sample_args_for_schema(props, sample_path=outside_file)
                outside_decision = app.policy_engine.evaluate(meta, outside_args)
                assert outside_decision.decision is PolicyDecisionKind.DENY, (
                    f"Tool '{meta.name}' allowed/gated unapproved path instead of DENY: "
                    f"{outside_decision.decision}"
                )
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_test001_executor_fails_closed_without_approval_across_all_domains(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    approved.mkdir()
    target_file = str(approved / "note.txt")
    future_iso = (datetime.now(UTC) + timedelta(hours=2)).isoformat()

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.s3.test001.executor"))
    await app.start()
    try:
        gated_calls: tuple[tuple[str, dict[str, Any]], ...] = (
            ("write_text_file", {"path": target_file, "content": "hello"}),
            ("create_directory", {"path": str(approved / "subdir")}),
            ("launch_application", {"app_name": "notepad.exe"}),
            ("send_keyboard_shortcut", {"keys": ["ctrl", "c"]}),
            ("read_clipboard", {}),
            ("capture_screenshot", {"output_path": str(approved / "cap.png")}),
            ("browser_navigate", {"url": "https://example.com"}),
            ("browser_fill_form", {"fields": {"#q": "test"}}),
            (
                "integration_send_email",
                {
                    "provider": "gmail",
                    "recipient_or_draft_id": "user@example.com",
                    "body_text": "hello",
                },
            ),
            (
                "integration_create_github_issue",
                {"repo": "owner/repo", "title": "Test issue"},
            ),
            (
                "multimodal_analyze_screenshot",
                {"prompt": "Read screen"},
            ),
            (
                "multimodal_approve_fix_action",
                {"action_id": "fix-123"},
            ),
            (
                "proactive_schedule_task",
                {
                    "title": "Test reminder",
                    "task_kind": "one_time_reminder",
                    "schedule_kind": "once",
                    "run_at": future_iso,
                },
            ),
            ("knowledge_delete_document", {"document_id": "doc-1"}),
        )

        for tool_name, arguments in gated_calls:
            res = await app.tool_executor.execute(
                ToolInvocationRequest(tool_name=tool_name, arguments=arguments)
            )
            assert res.status in (
                ToolExecutionStatus.APPROVAL_REQUIRED,
                ToolExecutionStatus.DENIED,
            ), f"Tool '{tool_name}' did not fail closed without ApprovalHandler: {res.status}"
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_perf001_official_api_http_client_pools_and_closes_cleanly(
    tmp_path: Path,
) -> None:
    call_count = 0

    def _handler(_request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(200, json={"full_name": "aman/aura", "open_issues_count": call_count})

    http_client = OfficialApiHttpClient(transport=httpx.MockTransport(_handler))
    mgr = ExternalIntegrationManager(http_client=http_client)
    await mgr.start()
    try:
        assert mgr.http_client is http_client
        assert http_client.is_client_open is False

        gh_policy = mgr.get_policy(IntegrationProviderId.GITHUB)
        mgr.connect(IntegrationProviderId.GITHUB, "aman", "gho_pool_test", gh_policy.read_scopes)

        req1 = IntegrationActionRequest(
            request_id="pool-1",
            provider_id=IntegrationProviderId.GITHUB,
            action=IntegrationActionKind.READ,
            operation_name="github_repo_status",
            target_resource="aman/aura",
        )
        res1 = await mgr.execute_action(req1)
        assert res1.allowed is True
        assert http_client.is_client_open is True
        first_client_id = id(http_client._client)

        req2 = IntegrationActionRequest(
            request_id="pool-2",
            provider_id=IntegrationProviderId.GITHUB,
            action=IntegrationActionKind.READ,
            operation_name="github_repo_status",
            target_resource="aman/aura",
        )
        res2 = await mgr.execute_action(req2)
        assert res2.allowed is True
        assert id(http_client._client) == first_client_id
        assert call_count == 2
    finally:
        await mgr.stop()

    assert http_client.is_client_open is False

    async with OfficialApiHttpClient(transport=httpx.MockTransport(_handler)) as ctx_client:
        assert ctx_client.is_client_open is True
        cid = id(ctx_client._client)
        out = await ctx_client.request_json(
            method="GET",
            url="https://api.github.com/repos/aman/aura",
            policy=gh_policy,
            access_token="gho_ctx",
        )
        assert out["full_name"] == "aman/aura"
        assert id(ctx_client._client) == cid
    assert ctx_client.is_client_open is False

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
    )
    app = Application(settings, logging.getLogger("test.aura.s3.perf001.app"))
    await app.start()
    try:
        app_http = app.integration_manager.http_client
        assert app_http is not None
        app_http._get_or_create_client()
        assert app_http.is_client_open is True
    finally:
        await app.shutdown()
    assert app_http.is_client_open is False
