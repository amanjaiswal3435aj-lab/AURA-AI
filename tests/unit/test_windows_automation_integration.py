"""Integration tests for Phase 7 Windows automation wiring in Settings and Application."""

import logging
from pathlib import Path

import pytest
from tests.unit.tool_registry_constants import EXPECTED_REGISTERED_TOOL_COUNT

from aura.agent import ApprovalDecision, ApprovalRequest, PolicyDecisionKind
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools import ToolExecutionStatus, ToolInvocationRequest


class _AlwaysApprove:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="integration_test",
        )


def test_settings_parses_windows_automation_boundaries_and_preserves_os_protections(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "docs"
    approved.mkdir()

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=str(approved),
        agent_allowed_applications="notepad.exe; code.exe, calc",
        agent_protected_processes="obs64.exe",
        agent_allow_desktop_input=True,
    )
    policy = settings.to_policy_config()

    assert policy.approved_directories == (approved.resolve(),)
    assert {"notepad.exe", "code.exe", "calc"} <= set(policy.allowed_applications)
    assert "obs64.exe" in policy.protected_processes
    assert "lsass.exe" in policy.protected_processes
    assert "explorer.exe" in policy.protected_processes
    assert policy.allow_desktop_input is True


@pytest.mark.asyncio
async def test_application_registers_all_30_tools_with_policy_and_audit_trails(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "sandbox"
    approved.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(approved,),
        agent_allowed_applications=frozenset({"notepad.exe"}),
        agent_allow_desktop_input=False,
    )
    app = Application(settings, logging.getLogger("test.aura.phase7.integration"))
    await app.start()

    try:
        names = {meta.name for meta in app.tool_registry.list_metadata()}
        assert len(names) == EXPECTED_REGISTERED_TOOL_COUNT
        assert {
            "search_files",
            "read_text_file",
            "get_system_info",
            "get_resource_usage",
            "get_disk_usage",
            "get_battery_status",
            "get_network_status",
            "list_running_processes",
            "create_directory",
            "write_text_file",
            "rename_path",
            "copy_path",
            "move_path",
            "preview_organize_folder",
            "apply_organize_folder",
            "create_project_structure",
            "extract_archive",
            "discover_installed_apps",
            "launch_application",
            "list_windows",
            "activate_window",
            "manage_window",
            "close_application",
            "interact_ui_control",
            "read_clipboard",
            "write_clipboard",
            "send_keyboard_shortcut",
            "perform_mouse_action",
            "capture_screenshot",
            "send_desktop_notification",
        } <= names

        # 1. Read-only system telemetry executes and logs a SUCCEEDED audit row.
        sys_res = await app.tool_executor.execute(
            ToolInvocationRequest(tool_name="get_system_info", arguments={})
        )
        assert sys_res.status is ToolExecutionStatus.SUCCEEDED

        # 2. Controlled file management inside approved folder succeeds with approval.
        approver = _AlwaysApprove()
        proj_res = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="create_project_structure",
                arguments={
                    "root_dir": str(approved),
                    "project_name": "starter-kit",
                    "template": "notes_workspace",
                },
            ),
            approval_handler=approver,
        )
        assert proj_res.status is ToolExecutionStatus.SUCCEEDED
        assert (approved / "starter-kit" / "topics" / "index.md").is_file()

        # 3. Outside directory, protected process, and disabled desktop input are DENIED.
        outside_res = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="write_text_file",
                arguments={"path": str(outside / "x.txt"), "content": "blocked"},
            ),
            approval_handler=approver,
        )
        assert outside_res.status is ToolExecutionStatus.DENIED

        protected_res = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="close_application",
                arguments={"app_name": "explorer.exe"},
            ),
            approval_handler=approver,
        )
        assert protected_res.status is ToolExecutionStatus.DENIED

        shortcut_res = await app.tool_executor.execute(
            ToolInvocationRequest(
                tool_name="send_keyboard_shortcut",
                arguments={"keys": ["ctrl", "c"]},
            ),
            approval_handler=approver,
        )
        assert shortcut_res.status is ToolExecutionStatus.DENIED

        # 4. Policy preview confirms allowlisted app is approval-gated, never auto-run.
        launch_meta = app.tool_registry.get("launch_application").metadata
        decision = app.policy_engine.evaluate(
            launch_meta,
            {"app_name": "notepad.exe"},
        )
        assert decision.decision is PolicyDecisionKind.REQUIRE_APPROVAL

        # 5. All 5 invocations were persisted to SQLite AuditRepository.
        audits = await app.audit_repository.list_records(limit=20)
        assert len(audits) == 5
    finally:
        await app.shutdown()
