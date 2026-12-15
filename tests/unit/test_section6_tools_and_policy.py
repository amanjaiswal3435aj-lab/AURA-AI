"""End-to-end ToolRegistry, PolicyEngine, and ToolExecutor tests for Section 6 browser tools."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from tests.unit.tool_registry_constants import EXPECTED_REGISTERED_TOOL_COUNT

from aura.agent.executor import ToolExecutor
from aura.agent.policy import ApprovalDecision, ApprovalRequest, PolicyDecisionKind
from aura.browser import (
    BrowserConfig,
    CapturedPageData,
    DeepWebResearchEngine,
    PersistentBrowserWorkflowEngine,
    PersistentProfileStore,
    SearchResultItem,
    WebPageWatcherService,
)
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools import (
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolRegistry,
    create_section6_browser_tools,
)

SECTION6_TOOL_NAMES = frozenset(
    {
        "browser.deep_research",
        "browser.export_research_report",
        "browser.persistent_profile_manage",
        "browser.persistent_workflow",
        "browser.web_page_watcher",
    }
)


class _ApprovalRecorder:
    def __init__(self, *, approve: bool) -> None:
        self._approve = approve
        self.requests: list[ApprovalRequest] = []

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=self._approve,
            decided_by="section6_tool_test",
        )


class _StubPersistentDriver:
    def __init__(self, html_body: str, url: str) -> None:
        self._html = html_body
        self._url = url

    async def open_profile(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def close(self) -> None:
        return None

    async def visit_and_capture(self, url: str, **kwargs: Any) -> CapturedPageData:
        return CapturedPageData(
            url=url,
            final_url=self._url,
            title="Tracker",
            html=self._html,
            selector_values={".status": "Delivered"},
        )

    async def fill_and_submit(self, url: str, fields: Any, **kwargs: Any) -> CapturedPageData:
        return CapturedPageData(url=url, final_url=self._url, title="Done", html=self._html)

    async def capture_binary_export(self, url: str, **kwargs: Any) -> str:
        return self._url


@pytest.mark.asyncio
async def test_application_registers_172_tools_and_enforces_section6_policy_gates(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    approved.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    # 1. Default settings (empty browser_allowed_domains) deny network Section 6 tools
    default_settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path / "default_app",
        agent_approved_directories=(approved,),
    )
    default_app = Application(default_settings, logging.getLogger("test.aura.s6.default"))
    await default_app.start()
    try:
        names = {m.name for m in default_app.tool_registry.list_metadata()}
        assert len(names) == EXPECTED_REGISTERED_TOOL_COUNT
        assert SECTION6_TOOL_NAMES <= names

        for net_tool in (
            "browser.deep_research",
            "browser.persistent_workflow",
            "browser.web_page_watcher",
        ):
            res = await default_app.tool_executor.execute(
                ToolInvocationRequest(
                    tool_name=net_tool,
                    arguments=(
                        {"topic": "AURA architecture"}
                        if net_tool == "browser.deep_research"
                        else {
                            "workflow": "track_status",
                            "profile_name": "p1",
                            "url": "https://docs.example.org/item",
                            "tracking_id": "T1",
                        }
                        if net_tool == "browser.persistent_workflow"
                        else {"operation": "list_watches"}
                    ),
                ),
                approval_handler=_ApprovalRecorder(approve=True),
            )
            assert res.status is ToolExecutionStatus.DENIED, net_tool
    finally:
        await default_app.shutdown()

    # 2. Configured allowlist gates all 5 Section 6 tools behind REQUIRE_APPROVAL
    configured_settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path / "configured_app",
        agent_approved_directories=(approved,),
        browser_allowed_domains=frozenset({"docs.example.org"}),
    )
    app = Application(configured_settings, logging.getLogger("test.aura.s6.configured"))
    await app.start()
    try:
        sample_args: dict[str, dict[str, Any]] = {
            "browser.deep_research": {"topic": "AURA policy engine"},
            "browser.export_research_report": {
                "output_path": str(approved / "out.md"),
                "topic": "AURA policy engine",
            },
            "browser.persistent_profile_manage": {"operation": "list"},
            "browser.persistent_workflow": {
                "workflow": "track_status",
                "profile_name": "main_prof",
                "url": "https://docs.example.org/pkg",
                "tracking_id": "PKG-1",
            },
            "browser.web_page_watcher": {"operation": "list_watches"},
        }
        for tool_name, args in sample_args.items():
            meta = app.tool_registry.get(tool_name).metadata
            decision = app.policy_engine.evaluate(meta, args)
            assert decision.decision is PolicyDecisionKind.REQUIRE_APPROVAL, tool_name

            # Fail closed when approval is denied
            deny_handler = _ApprovalRecorder(approve=False)
            blocked = await app.tool_executor.execute(
                ToolInvocationRequest(tool_name=tool_name, arguments=args),
                approval_handler=deny_handler,
            )
            assert blocked.status in (
                ToolExecutionStatus.APPROVAL_REQUIRED,
                ToolExecutionStatus.DENIED,
            )

        # Outside approved_directories path is denied deterministically
        outside_decision = app.policy_engine.evaluate(
            app.tool_registry.get("browser.export_research_report").metadata,
            {"output_path": str(outside / "leak.md"), "topic": "AURA"},
        )
        assert outside_decision.decision is PolicyDecisionKind.DENY

        # Disallowed domain URL is denied deterministically
        evil_decision = app.policy_engine.evaluate(
            app.tool_registry.get("browser.web_page_watcher").metadata,
            {
                "operation": "add_watch",
                "name": "Bad",
                "url": "https://untrusted.invalid/feed.xml",
            },
        )
        assert evil_decision.decision is PolicyDecisionKind.DENY
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_section6_tools_execute_end_to_end_when_approved(tmp_path: Path) -> None:
    approved = tmp_path / "workspace"
    approved.mkdir()

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path / "app",
        agent_approved_directories=(approved,),
        browser_allowed_domains=frozenset({"docs.example.org"}),
    )
    app = Application(settings, logging.getLogger("test.aura.s6.e2e"))
    await app.start()
    try:
        bcfg: BrowserConfig = settings.to_browser_config()

        async def _search(query: str, limit: int) -> list[SearchResultItem]:
            return [
                SearchResultItem(
                    rank=1,
                    title="AURA Docs",
                    url="https://docs.example.org/guide",
                    domain="docs.example.org",
                )
            ][:limit]

        async def _fetch(url: str) -> tuple[str, str, int | None, str | None]:
            return (
                url,
                "<html><title>AURA Guide</title><body>"
                "<p>AURA enforces fail-closed policy.</p></body></html>",
                200,
                "text/html",
            )

        research_engine = DeepWebResearchEngine(
            bcfg,
            search_provider=_search,
            page_fetcher=_fetch,
        )
        profile_store = PersistentProfileStore(tmp_path / "profiles")
        workflow_engine = PersistentBrowserWorkflowEngine(
            bcfg,
            profile_store,
            allowed_export_roots=[approved],
            driver_factory=lambda: _StubPersistentDriver(
                "<html><body><p class='status'>Delivered</p></body></html>",
                "https://docs.example.org/pkg/1",
            ),
        )
        watcher_service = WebPageWatcherService(
            bcfg,
            tmp_path / "watchers.db",
            fetcher=_fetch,
        )

        registry = ToolRegistry()
        for tool in create_section6_browser_tools(
            bcfg,
            approved_directories=[approved],
            research_engine=research_engine,
            workflow_engine=workflow_engine,
            watcher_service=watcher_service,
        ):
            registry.register(tool)

        executor = ToolExecutor(
            registry,
            app.policy_engine,
            audit_repository=app.audit_repository,
        )
        approver = _ApprovalRecorder(approve=True)

        # 1. Deep research
        r_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="browser.deep_research",
                arguments={"topic": "AURA policy", "max_queries": 1},
            ),
            approval_handler=approver,
        )
        assert r_res.status is ToolExecutionStatus.SUCCEEDED
        assert r_res.output is not None
        assert r_res.output["verified"] is True

        # 2. Export research report to Markdown
        exp_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="browser.export_research_report",
                arguments={
                    "output_path": str(approved / "summary.md"),
                    "export_format": "markdown",
                    "report_payload": r_res.output["report_payload"],
                },
            ),
            approval_handler=approver,
        )
        assert exp_res.status is ToolExecutionStatus.SUCCEEDED
        assert (approved / "summary.md").is_file()

        # 3. Create & approve isolated profile, then run tracking workflow
        prof_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="browser.persistent_profile_manage",
                arguments={
                    "operation": "create",
                    "profile_name": "tracker_prof",
                    "approved_domains": ["docs.example.org"],
                    "mark_approved": True,
                },
            ),
            approval_handler=approver,
        )
        assert prof_res.status is ToolExecutionStatus.SUCCEEDED

        wf_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="browser.persistent_workflow",
                arguments={
                    "workflow": "track_status",
                    "profile_name": "tracker_prof",
                    "url": "https://docs.example.org/pkg/1",
                    "tracking_id": "PKG-99",
                    "status_selector": ".status",
                },
            ),
            approval_handler=approver,
        )
        assert wf_res.status is ToolExecutionStatus.SUCCEEDED
        assert wf_res.output is not None
        assert wf_res.output["result"]["status"] == "delivered"

        # 4. Register & check Web Page Watcher
        add_watch = await executor.execute(
            ToolInvocationRequest(
                tool_name="browser.web_page_watcher",
                arguments={
                    "operation": "add_watch",
                    "watch_id": "w_guide",
                    "name": "Guide Watch",
                    "url": "https://docs.example.org/guide",
                },
            ),
            approval_handler=approver,
        )
        assert add_watch.status is ToolExecutionStatus.SUCCEEDED

        chk_watch = await executor.execute(
            ToolInvocationRequest(
                tool_name="browser.web_page_watcher",
                arguments={"operation": "check_watch", "watch_id": "w_guide"},
            ),
            approval_handler=approver,
        )
        assert chk_watch.status is ToolExecutionStatus.SUCCEEDED
        assert chk_watch.output is not None
        assert chk_watch.output["check_results"][0]["is_baseline"] is True
        assert len(approver.requests) == 6
    finally:
        await app.shutdown()
