"""Integration tests for Phase 15B ProactiveService wiring, tools, and restarts."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aura.core.application import Application
from aura.core.config import Settings
from aura.proactive import (
    AutomationActionKind,
    AutomationTriggerKind,
    NotificationStatus,
    ProactiveConfig,
    ProactiveRunStatus,
    ProactiveService,
    ProactiveTaskKind,
    ProactiveTaskStatus,
    ScheduleKind,
    ScheduleSpec,
)
from aura.tools.contracts import ToolRiskLevel
from aura.tools.proactive import (
    ListProactiveNotificationsInput,
    ListProactiveTasksInput,
    ManageAutomationRuleInput,
    ManageProactiveTaskInput,
    ScheduleProactiveTaskInput,
    UpdateProactiveNotificationInput,
)


def test_settings_builds_proactive_config(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        proactive_default_timezone="Asia/Kolkata",
        proactive_poll_interval_seconds=2.5,
        proactive_max_concurrent_runs=4,
        proactive_quiet_hours_start="22:30",
        proactive_quiet_hours_end="06:30",
    )
    cfg = settings.to_proactive_config()
    assert isinstance(cfg, ProactiveConfig)
    assert cfg.default_timezone == "Asia/Kolkata"
    assert cfg.poll_interval_seconds == 2.5
    assert cfg.max_concurrent_runs == 4
    assert cfg.quiet_hours_start == "22:30"
    assert cfg.quiet_hours_end == "06:30"
    assert cfg.require_explicit_user_configuration is True


@pytest.mark.asyncio
async def test_application_wires_proactive_service_tools_and_survives_restart(
    tmp_path: Path,
) -> None:
    logger = logging.getLogger("aura.test.phase15b")
    settings1 = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
        proactive_default_timezone="Asia/Kolkata",
    )
    app1 = Application(settings1, logger)
    assert ProactiveService in app1.registered_service_keys
    assert isinstance(app1.proactive_service, ProactiveService)
    assert app1.proactive_service.is_running is False

    expected_tools = {
        "proactive_schedule_task",
        "proactive_list_tasks",
        "proactive_manage_task",
        "proactive_manage_rules",
        "proactive_list_notifications",
        "proactive_update_notification",
    }
    registered_names = {m.name for m in app1.tool_registry.list_metadata()}
    assert expected_tools.issubset(registered_names)

    t0 = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)
    await app1.start()
    assert app1.proactive_service.is_running is True

    schedule_tool = app1.tool_registry.get("proactive_schedule_task")
    sched_out = await schedule_tool.execute(
        ScheduleProactiveTaskInput(
            title="Evening revision reminder",
            task_kind=ProactiveTaskKind.ONE_TIME_REMINDER,
            schedule_kind=ScheduleKind.ONCE,
            timezone="Asia/Kolkata",
            run_at=t0 + timedelta(minutes=15),
            payload={"message": "Review partial differential equations."},
        )
    )
    assert sched_out.allowed is True
    task_id = sched_out.data["task"]["task_id"]

    rules_tool = app1.tool_registry.get("proactive_manage_rules")
    rule_out = await rules_tool.execute(
        ManageAutomationRuleInput(
            operation="create",
            name="Notify on completion",
            trigger_kind=AutomationTriggerKind.TASK_COMPLETED,
            action_kind=AutomationActionKind.NOTIFY,
            condition={"task_ids": [task_id]},
            action_config={"title": "Revision logged", "body": "Reminder delivered."},
        )
    )
    assert rule_out.allowed is True
    rule_id = rule_out.data["rule"]["rule_id"]

    manage_tool = app1.tool_registry.get("proactive_manage_task")
    paused_out = await manage_tool.execute(
        ManageProactiveTaskInput(operation="pause_task", task_id=task_id)
    )
    assert paused_out.status == ProactiveTaskStatus.PAUSED.value
    resumed_out = await manage_tool.execute(
        ManageProactiveTaskInput(operation="resume_task", task_id=task_id)
    )
    assert resumed_out.status == ProactiveTaskStatus.SCHEDULED.value

    await app1.shutdown()
    assert app1.proactive_service.is_running is False

    settings2 = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
        proactive_default_timezone="Asia/Kolkata",
    )
    app2 = Application(settings2, logger)
    await app2.start()

    list_tool = app2.tool_registry.get("proactive_list_tasks")
    listed = await list_tool.execute(ListProactiveTasksInput())
    assert any(t["task_id"] == task_id for t in listed.data["tasks"])

    runs = await app2.proactive_service.tick(now=t0 + timedelta(minutes=15))
    assert len(runs) == 1
    assert runs[0].status is ProactiveRunStatus.SUCCEEDED

    notif_list_tool = app2.tool_registry.get("proactive_list_notifications")
    notifs_out = await notif_list_tool.execute(ListProactiveNotificationsInput(task_id=task_id))
    assert len(notifs_out.data["notifications"]) >= 2
    assert len(notifs_out.data["runs"]) == 1

    first_ntf_id = notifs_out.data["notifications"][0]["notification_id"]
    notif_upd_tool = app2.tool_registry.get("proactive_update_notification")
    ack_out = await notif_upd_tool.execute(
        UpdateProactiveNotificationInput(notification_id=first_ntf_id, operation="acknowledge")
    )
    assert ack_out.status == NotificationStatus.ACKNOWLEDGED.value

    rules_tool_2 = app2.tool_registry.get("proactive_manage_rules")
    dis_out = await rules_tool_2.execute(
        ManageAutomationRuleInput(operation="disable", rule_id=rule_id)
    )
    assert dis_out.status == "disabled"

    await app2.shutdown()


@pytest.mark.asyncio
async def test_application_scheduled_workflow_bridge_enforces_approval(tmp_path: Path) -> None:
    logger = logging.getLogger("aura.test.phase15b.workflow")
    sample_file = tmp_path / "notes.txt"
    sample_file.write_text("AURA phase 15 scheduled workflow test", encoding="utf-8")

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        agent_approved_directories=(tmp_path,),
    )
    app = Application(settings, logger)
    t0 = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
    await app.start()

    search_tool_name = next(
        m.name
        for m in app.tool_registry.list_metadata()
        if "search" in m.name and "file" in m.name
    )

    wf_def = {
        "workflow_id": "wf_p15_readonly_check",
        "name": "Phase 15 Search File Check",
        "steps": [
            {
                "step_id": "find_notes",
                "title": "Search sample notes file",
                "tool_name": search_tool_name,
                "arguments": {"query": "scheduled workflow", "directory": str(tmp_path)},
            }
        ],
    }

    task = await app.proactive_service.schedule_task(
        title="Scheduled file verification workflow",
        task_kind=ProactiveTaskKind.SCHEDULED_WORKFLOW,
        schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t0),
        payload={"workflow_id": "wf_p15_readonly_check", "parameters": {"definition": wf_def}},
        permission_scope=ToolRiskLevel.LOCAL_WRITE,
        now=t0,
    )

    blocked = await app.proactive_service.tick(now=t0)
    assert blocked[0].status is ProactiveRunStatus.AWAITING_APPROVAL

    await app.proactive_service.approve_task(task.task_id, now=t0 + timedelta(seconds=10))
    runs = await app.proactive_service.tick(now=t0 + timedelta(seconds=10))
    assert runs[0].status is ProactiveRunStatus.SUCCEEDED
    wf_out = (runs[0].output or {}).get("workflow_result", {})
    assert wf_out.get("workflow_id") == "wf_p15_readonly_check"
    assert wf_out.get("status") == "completed"
    assert wf_out.get("completed_steps") == ["find_notes"]

    await app.shutdown()