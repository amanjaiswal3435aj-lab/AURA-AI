"""End-to-end PolicyEngine and ToolExecutor tests for Section 5 automation tools."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from aura.agent.executor import ToolExecutor, compute_arguments_digest
from aura.agent.policy import (
    ApprovalDecision,
    ApprovalRequest,
    PolicyConfig,
    PolicyDecisionKind,
    PolicyEngine,
)
from aura.automation import DeveloperGitCopilot, WindowsOsController
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools import ToolRegistry, ToolRiskLevel, create_section5_automation_tools
from aura.tools.contracts import ToolExecutionStatus, ToolInvocationRequest

DIRECT_SECTION5_TOOLS = frozenset(
    {
        "automation.clipboard_history",
        "automation.dev_git_copilot",
    }
)

ASK_FIRST_SECTION5_TOOLS = frozenset(
    {
        "automation.smart_file_organizer",
        "automation.system_health_guard",
        "automation.windows_os_control",
        "automation.sandbox_code_runner",
    }
)

BLOCKED_STATUSES = (
    ToolExecutionStatus.APPROVAL_REQUIRED,
    ToolExecutionStatus.DENIED,
)


class _RecordingApprovalHandler:
    """Deterministic approval handler recording requests with configurable decision mode."""

    def __init__(
        self,
        *,
        approve: bool,
        tamper_digest: bool = False,
        tamper_invocation: bool = False,
    ) -> None:
        self._approve = approve
        self._tamper_digest = tamper_digest
        self._tamper_invocation = tamper_invocation
        self.requests: list[ApprovalRequest] = []

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        digest = "0" * 64 if self._tamper_digest else request.arguments_digest
        inv_id = uuid4() if self._tamper_invocation else request.invocation_id
        return ApprovalDecision(
            request_id=request.request_id,
            approved=self._approve,
            decided_by="section5_policy_test",
            note="Approved by test" if self._approve else "Denied by test",
            invocation_id=inv_id,
            arguments_digest=digest,
        )


def _seed_workspace(approved: Path) -> Path:
    approved.mkdir(parents=True, exist_ok=True)
    (approved / "notes.txt").write_text("hello section5", encoding="utf-8")
    src_dir = approved / "src"
    src_dir.mkdir(exist_ok=True)
    (src_dir / "demo.py").write_text(
        "def greet() -> str:\n    return 'hi'\n",
        encoding="utf-8",
    )
    cache_dir = approved / "cache"
    cache_dir.mkdir(exist_ok=True)
    (cache_dir / "old.tmp").write_bytes(b"temp-bytes")
    return cache_dir


def _section5_sample_calls(
    approved: Path,
    cache_dir: Path,
    *,
    os_dry_run: bool = True,
) -> dict[str, dict[str, Any]]:
    return {
        "automation.clipboard_history": {
            "operation": "record",
            "text": '{"b":2,"a":1}',
        },
        "automation.dev_git_copilot": {
            "operation": "search_code",
            "query": "def greet",
            "extensions": [".py"],
        },
        "automation.smart_file_organizer": {
            "operation": "plan_rename",
            "directory": str(approved),
            "instruction": "add prefix work_",
            "glob_pattern": "*.txt",
        },
        "automation.system_health_guard": {
            "operation": "snapshot_and_evaluate",
            "disk_path": str(approved),
            "temp_dirs": [str(cache_dir)],
            "dry_run": True,
        },
        "automation.windows_os_control": {
            "action": "set_wireless_state",
            "target": "wifi",
            "enabled": False,
            "dry_run": os_dry_run,
        },
        "automation.sandbox_code_runner": {
            "code": "print('hello-policy-sandbox')",
            "language": "python",
        },
    }


@pytest.mark.asyncio
async def test_policy_engine_classifies_all_six_section5_tools_direct_vs_ask_first(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    cache_dir = _seed_workspace(approved)
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.section5.policy_tiers"))
    await app.start()
    try:
        calls = _section5_sample_calls(approved, cache_dir, os_dry_run=True)
        for tool_name in DIRECT_SECTION5_TOOLS:
            meta = app.tool_registry.get(tool_name).metadata
            assert meta.risk_level is ToolRiskLevel.READ_ONLY
            decision = app.policy_engine.evaluate(meta, calls[tool_name])
            assert decision.decision is PolicyDecisionKind.ALLOW, tool_name

        for tool_name in ASK_FIRST_SECTION5_TOOLS:
            meta = app.tool_registry.get(tool_name).metadata
            assert meta.risk_level in (ToolRiskLevel.LOCAL_WRITE, ToolRiskLevel.SYSTEM_ACTION)
            decision = app.policy_engine.evaluate(meta, calls[tool_name])
            assert decision.decision is PolicyDecisionKind.REQUIRE_APPROVAL, tool_name

        # Explicit policy deny overrides even Direct READ_ONLY tools
        deny_engine = PolicyEngine(
            PolicyConfig(denied_tools=frozenset({"automation.clipboard_history"}))
        )
        denied = deny_engine.evaluate(
            app.tool_registry.get("automation.clipboard_history").metadata,
            calls["automation.clipboard_history"],
        )
        assert denied.decision is PolicyDecisionKind.DENY
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_tool_executor_direct_tools_bypass_approval_and_ask_first_fail_closed(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    cache_dir = _seed_workspace(approved)
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.section5.fail_closed"))
    await app.start()
    try:
        calls = _section5_sample_calls(approved, cache_dir, os_dry_run=True)

        # 1. Direct tools succeed without triggering approval prompts
        deny_handler = _RecordingApprovalHandler(approve=False)
        for tool_name in sorted(DIRECT_SECTION5_TOOLS):
            res = await app.tool_executor.execute(
                ToolInvocationRequest(tool_name=tool_name, arguments=calls[tool_name]),
                approval_handler=deny_handler,
            )
            assert res.status is ToolExecutionStatus.SUCCEEDED, (
                f"Direct tool '{tool_name}' failed: {res.status} / {res.error}"
            )
        assert deny_handler.requests == []

        # 2. Ask First tools fail closed under default DenyAllApprovalHandler
        for tool_name in sorted(ASK_FIRST_SECTION5_TOOLS):
            res = await app.tool_executor.execute(
                ToolInvocationRequest(tool_name=tool_name, arguments=calls[tool_name]),
            )
            assert res.status in BLOCKED_STATUSES, (
                f"Ask First tool '{tool_name}' did not fail closed by default: {res.status}"
            )

        # 3. Ask First tools fail closed under explicit user denial and emit bound ApprovalRequests
        for tool_name in sorted(ASK_FIRST_SECTION5_TOOLS):
            req = ToolInvocationRequest(tool_name=tool_name, arguments=calls[tool_name])
            res = await app.tool_executor.execute(req, approval_handler=deny_handler)
            assert res.status in BLOCKED_STATUSES, (
                f"Ask First tool '{tool_name}' did not fail closed on denial: {res.status}"
            )

        assert {r.tool_name for r in deny_handler.requests} == ASK_FIRST_SECTION5_TOOLS
        for approval_req in deny_handler.requests:
            assert approval_req.arguments_digest is not None
            assert len(approval_req.arguments_digest) == 64
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_tool_executor_enforces_approval_binding_and_blocks_side_effects_on_denial(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    cache_dir = _seed_workspace(approved)
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.section5.binding"))
    await app.start()
    try:
        executed_os_cmds: list[list[str]] = []
        registry = ToolRegistry()
        for tool in create_section5_automation_tools(
            [approved],
            repo_root=approved,
            chart_output_dir=approved / "charts",
            os_controller=WindowsOsController(
                command_runner=lambda cmd: (executed_os_cmds.append(cmd), "ok")[1],
                dry_run_default=True,
            ),
            dev_copilot=DeveloperGitCopilot(
                approved,
                command_runner=lambda _cmd, _cwd: (0, "2 passed in 0.05s", ""),
            ),
        ):
            registry.register(tool)

        executor = ToolExecutor(
            registry,
            app.policy_engine,
            audit_repository=app.audit_repository,
        )
        calls = _section5_sample_calls(approved, cache_dir, os_dry_run=False)

        # 1. Explicit denial blocks WindowsOsControlTool side effects completely
        deny_handler = _RecordingApprovalHandler(approve=False)
        denied_os = await executor.execute(
            ToolInvocationRequest(
                tool_name="automation.windows_os_control",
                arguments=calls["automation.windows_os_control"],
            ),
            approval_handler=deny_handler,
        )
        assert denied_os.status in BLOCKED_STATUSES
        assert executed_os_cmds == []

        # 2. Tampered arguments_digest fails closed with zero side effects
        bad_digest_handler = _RecordingApprovalHandler(approve=True, tamper_digest=True)
        tampered_digest_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="automation.windows_os_control",
                arguments=calls["automation.windows_os_control"],
            ),
            approval_handler=bad_digest_handler,
        )
        assert tampered_digest_res.status in BLOCKED_STATUSES
        assert executed_os_cmds == []

        # 3. Tampered invocation_id fails closed with zero side effects
        bad_inv_handler = _RecordingApprovalHandler(approve=True, tamper_invocation=True)
        tampered_inv_res = await executor.execute(
            ToolInvocationRequest(
                tool_name="automation.windows_os_control",
                arguments=calls["automation.windows_os_control"],
            ),
            approval_handler=bad_inv_handler,
        )
        assert tampered_inv_res.status in BLOCKED_STATUSES
        assert executed_os_cmds == []

        # 4. Valid bound approval executes all four Ask First tools and persists audit logs
        approve_handler = _RecordingApprovalHandler(approve=True)
        for tool_name in sorted(ASK_FIRST_SECTION5_TOOLS):
            req = ToolInvocationRequest(tool_name=tool_name, arguments=calls[tool_name])
            res = await executor.execute(req, approval_handler=approve_handler)
            assert res.status is ToolExecutionStatus.SUCCEEDED, (
                f"Approved tool '{tool_name}' failed: {res.status} / {res.error}"
            )
            assert res.audit_persisted is True

            payload = getattr(res, "output", None)
            assert isinstance(payload, dict)
            if tool_name == "automation.windows_os_control":
                assert payload.get("executed") is True
                assert payload.get("permission_tier") == "Ask First"
            elif tool_name == "automation.sandbox_code_runner":
                assert "hello-policy-sandbox" in str(payload.get("stdout", ""))

        assert len(executed_os_cmds) == 1
        assert {r.tool_name for r in approve_handler.requests} == ASK_FIRST_SECTION5_TOOLS
    finally:
        await app.shutdown()


@pytest.mark.asyncio
async def test_application_tool_executor_runs_all_six_section5_tools_end_to_end(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    cache_dir = _seed_workspace(approved)
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
    )
    app = Application(settings, logging.getLogger("test.aura.section5.e2e_approved"))
    await app.start()
    try:
        calls = _section5_sample_calls(approved, cache_dir, os_dry_run=True)
        approve_handler = _RecordingApprovalHandler(approve=True)

        for tool_name, arguments in calls.items():
            req = ToolInvocationRequest(tool_name=tool_name, arguments=arguments)
            res = await app.tool_executor.execute(req, approval_handler=approve_handler)
            assert res.status is ToolExecutionStatus.SUCCEEDED, (
                f"Section 5 tool '{tool_name}' failed via Application: {res.status} / {res.error}"
            )
            assert res.audit_persisted is True

        # Only the 4 Ask First tools should have prompted for approval; 2 Direct tools bypassed
        assert len(approve_handler.requests) == len(ASK_FIRST_SECTION5_TOOLS)
        assert {r.tool_name for r in approve_handler.requests} == ASK_FIRST_SECTION5_TOOLS

        # Confirm each approval digest matches validated canonical arguments
        for approval_req in approve_handler.requests:
            validated = app.tool_registry.validate_arguments(
                approval_req.tool_name,
                calls[approval_req.tool_name],
            )
            expected_digest = compute_arguments_digest(validated.model_dump(mode="json"))
            assert approval_req.arguments_digest == expected_digest
    finally:
        await app.shutdown()
