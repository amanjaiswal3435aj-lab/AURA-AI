"""Unit tests for Section 5 automation tool registry registration and permission tiers."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from tests.unit.tool_registry_constants import EXPECTED_REGISTERED_TOOL_COUNT

from aura.automation import DeveloperGitCopilot, WindowsOsController
from aura.core.application import Application
from aura.core.config import Settings
from aura.tools import ToolRegistry, ToolRiskLevel, create_section5_automation_tools


@pytest.mark.asyncio
async def test_section5_tools_register_with_expected_risk_tiers_and_execute(
    tmp_path: Path,
) -> None:
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "demo.py").write_text(
        "def greet() -> str:\n    return 'hi'\n", encoding="utf-8"
    )
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    (cache_dir / "old.tmp").write_bytes(b"temp-bytes")

    executed_os_cmds: list[list[str]] = []
    tools = create_section5_automation_tools(
        [tmp_path],
        repo_root=tmp_path,
        chart_output_dir=tmp_path / "charts",
        os_controller=WindowsOsController(
            command_runner=lambda cmd: (executed_os_cmds.append(cmd), "ok")[1],
            dry_run_default=True,
        ),
        dev_copilot=DeveloperGitCopilot(
            tmp_path,
            command_runner=lambda _cmd, _cwd: (0, "3 passed in 0.10s", ""),
        ),
    )

    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)

    expected_risks = {
        "automation.clipboard_history": ToolRiskLevel.READ_ONLY,
        "automation.dev_git_copilot": ToolRiskLevel.READ_ONLY,
        "automation.smart_file_organizer": ToolRiskLevel.LOCAL_WRITE,
        "automation.system_health_guard": ToolRiskLevel.LOCAL_WRITE,
        "automation.windows_os_control": ToolRiskLevel.SYSTEM_ACTION,
        "automation.sandbox_code_runner": ToolRiskLevel.SYSTEM_ACTION,
    }
    assert set(registry.tool_names) == set(expected_risks)
    for name, expected_risk in expected_risks.items():
        assert registry.get(name).metadata.risk_level == expected_risk

    direct_names = {m.name for m in registry.list_metadata(max_risk=ToolRiskLevel.READ_ONLY)}
    assert direct_names == {"automation.clipboard_history", "automation.dev_git_copilot"}

    # 1. SmartFileOrganizerTool (dry-run plan + apply)
    org_tool = registry.get("automation.smart_file_organizer")
    plan_params = registry.validate_arguments(
        "automation.smart_file_organizer",
        {
            "operation": "plan_rename",
            "directory": str(tmp_path),
            "instruction": "add prefix work_",
            "glob_pattern": "*.txt",
        },
    )
    plan_out = await org_tool.execute(plan_params)
    assert plan_out.permission_tier == "Direct"
    assert plan_out.executed is False
    assert plan_out.action_count == 1

    # 2. WindowsOsControlTool (dry-run preview vs Ask First wireless toggle)
    os_tool = registry.get("automation.windows_os_control")
    os_preview = await os_tool.execute(
        registry.validate_arguments(
            "automation.windows_os_control",
            {"action": "set_dark_mode", "enabled": True, "dry_run": True},
        )
    )
    assert os_preview.executed is False
    assert os_preview.permission_tier == "Direct"

    wifi_out = await os_tool.execute(
        registry.validate_arguments(
            "automation.windows_os_control",
            {"action": "set_wireless_state", "target": "wifi", "enabled": False, "dry_run": False},
        )
    )
    assert wifi_out.executed is True
    assert wifi_out.permission_tier == "Ask First"
    assert len(executed_os_cmds) == 1

    # 3. ClipboardHistoryTool (record + JSON format)
    clip_tool = registry.get("automation.clipboard_history")
    rec_out = await clip_tool.execute(
        registry.validate_arguments(
            "automation.clipboard_history",
            {"operation": "record", "text": '{"b":2,"a":1}'},
        )
    )
    assert rec_out.entry_id == "clip_1"
    fmt_out = await clip_tool.execute(
        registry.validate_arguments(
            "automation.clipboard_history",
            {
                "operation": "transform",
                "entry_id": "clip_1",
                "transform_mode": "format_json",
            },
        )
    )
    assert '"a": 1' in fmt_out.transformed_text

    # 4. DeveloperGitCopilotTool (code search + tests)
    dev_tool = registry.get("automation.dev_git_copilot")
    search_out = await dev_tool.execute(
        registry.validate_arguments(
            "automation.dev_git_copilot",
            {"operation": "search_code", "query": "def greet", "extensions": [".py"]},
        )
    )
    assert len(search_out.items) == 1
    assert "src/demo.py:1" in search_out.items[0]

    # 5. SandboxedCodeRunnerTool
    sandbox_tool = registry.get("automation.sandbox_code_runner")
    sb_out = await sandbox_tool.execute(
        registry.validate_arguments(
            "automation.sandbox_code_runner",
            {"code": "print('hello-sandbox')", "language": "python"},
        )
    )
    assert sb_out.exit_code == 0
    assert sb_out.permission_tier == "Ask First"
    assert "hello-sandbox" in sb_out.stdout

    # 6. SystemHealthGuardTool (dry-run cleanup inside approved root)
    health_tool = registry.get("automation.system_health_guard")
    clean_out = await health_tool.execute(
        registry.validate_arguments(
            "automation.system_health_guard",
            {
                "operation": "cleanup_temp_caches",
                "temp_dirs": [str(cache_dir)],
                "dry_run": True,
            },
        )
    )
    assert clean_out.permission_tier == "Direct"
    assert "matched=1 files" in clean_out.cleanup_summary
    assert (cache_dir / "old.tmp").exists()


@pytest.mark.asyncio
async def test_application_registers_all_section5_automation_tools(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.section5_registry"))
    await app.start()
    try:
        for tool_name in (
            "automation.smart_file_organizer",
            "automation.windows_os_control",
            "automation.clipboard_history",
            "automation.dev_git_copilot",
            "automation.sandbox_code_runner",
            "automation.system_health_guard",
        ):
            assert app.tool_registry.has(tool_name)
        assert len(app.tool_registry.list_metadata()) == EXPECTED_REGISTERED_TOOL_COUNT
    finally:
        await app.shutdown()
