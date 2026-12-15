"""User-visible agent tools for Phase 15 Proactive Personal Assistant."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from aura.proactive.contracts import (
    AutomationActionKind,
    AutomationTriggerKind,
    NotificationStatus,
    ProactiveRetryPolicy,
    ProactiveTaskKind,
    ProactiveTaskStatus,
    ScheduleKind,
    ScheduleSpec,
)
from aura.proactive.exceptions import ProactiveError
from aura.proactive.service import ProactiveService
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
    is_current_execution_approved,
)


class ProactiveToolOutput(StrictToolModel):
    """Structured transparent output returned by Phase 15 proactive tools."""

    action: str
    allowed: bool
    status: str
    summary: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


class ScheduleProactiveTaskInput(StrictToolModel):
    """Input for creating a user-configured scheduled task or reminder."""

    title: str = Field(min_length=1, max_length=200)
    task_kind: ProactiveTaskKind
    schedule_kind: ScheduleKind
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    run_at: datetime | None = None
    interval_seconds: int | None = Field(default=None, ge=10, le=31_536_000)
    time_of_day: str | None = None
    weekdays: tuple[int, ...] = ()
    day_of_month: int | None = Field(default=None, ge=1, le=31)
    end_at: datetime | None = None
    max_runs: int | None = Field(default=None, ge=1, le=100_000)
    description: str = Field(default="", max_length=2000)
    priority: int = Field(default=50, ge=1, le=100)
    payload: dict[str, Any] = Field(default_factory=dict)
    permission_scope: ToolRiskLevel = ToolRiskLevel.READ_ONLY
    max_attempts: int = Field(default=3, ge=1, le=10)
    initial_retry_delay_seconds: float = Field(default=30.0, ge=0.0, le=86400.0)


class ListProactiveTasksInput(StrictToolModel):
    """Input for inspecting scheduled tasks and operational scheduler status."""

    status: ProactiveTaskStatus | None = None
    task_kind: ProactiveTaskKind | None = None
    limit: int = Field(default=50, ge=1, le=200)


class ManageProactiveTaskInput(StrictToolModel):
    """Input for pausing, resuming, approving, cancelling a task or scheduler."""

    operation: Literal[
        "pause_task",
        "resume_task",
        "approve_task",
        "cancel_task",
        "pause_scheduler",
        "resume_scheduler",
    ]
    task_id: str | None = Field(default=None, max_length=64)


class ManageAutomationRuleInput(StrictToolModel):
    """Input for creating, listing, enabling, or disabling automation rules."""

    operation: Literal["create", "list", "enable", "disable"]
    rule_id: str | None = Field(default=None, max_length=64)
    name: str | None = Field(default=None, max_length=200)
    description: str = Field(default="", max_length=2000)
    trigger_kind: AutomationTriggerKind | None = None
    action_kind: AutomationActionKind | None = None
    condition: dict[str, Any] = Field(default_factory=dict)
    action_config: dict[str, Any] = Field(default_factory=dict)
    cooldown_seconds: int = Field(default=0, ge=0, le=604_800)

    @model_validator(mode="after")
    def _reject_approved_in_action_config(self) -> ManageAutomationRuleInput:
        if isinstance(self.action_config, dict) and "approved" in self.action_config:
            raise ValueError(
                "action_config must not set 'approved'; approval is server-controlled."
            )
        return self


class ListProactiveNotificationsInput(StrictToolModel):
    """Input for listing proactive notifications and recent task runs."""

    status: NotificationStatus | None = None
    task_id: str | None = Field(default=None, max_length=64)
    include_runs: bool = True
    limit: int = Field(default=30, ge=1, le=200)


class UpdateProactiveNotificationInput(StrictToolModel):
    """Input for acknowledging, dismissing, reading, or snoozing a notification."""

    notification_id: str = Field(min_length=1, max_length=64)
    operation: Literal["read", "acknowledge", "dismiss", "snooze"]
    snooze_minutes: int = Field(default=15, ge=1, le=10_080)


class _ProactiveToolBase:
    """Shared structural Tool implementation for Phase 15 proactive tools."""

    def __init__(
        self,
        service: ProactiveService,
        metadata: ToolMetadata,
        input_cls: type[BaseModel],
    ) -> None:
        self._service = service
        self._metadata = metadata
        self._input_cls = input_cls

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[BaseModel]:
        return self._input_cls

    @property
    def output_model(self) -> type[BaseModel]:
        return ProactiveToolOutput


class ProactiveScheduleTaskTool(_ProactiveToolBase):
    """Create a visible, user-configured scheduled task or reminder."""

    def __init__(self, service: ProactiveService) -> None:
        super().__init__(
            service,
            ToolMetadata(
                name="proactive_schedule_task",
                description=(
                    "Create a persistent, user-configured scheduled task or reminder "
                    "(one-time, interval, daily, weekly, or monthly with timezone/DST support)."
                ),
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            ScheduleProactiveTaskInput,
        )

    async def execute(self, params: ScheduleProactiveTaskInput) -> ProactiveToolOutput:
        try:
            spec = ScheduleSpec(
                kind=params.schedule_kind,
                timezone=params.timezone,
                run_at=params.run_at,
                interval_seconds=params.interval_seconds,
                time_of_day=params.time_of_day,
                weekdays=params.weekdays,
                day_of_month=params.day_of_month,
                end_at=params.end_at,
                max_runs=params.max_runs,
            )
            retry_policy = ProactiveRetryPolicy(
                max_attempts=params.max_attempts,
                initial_delay_seconds=params.initial_retry_delay_seconds,
                max_delay_seconds=max(3600.0, params.initial_retry_delay_seconds),
            )
            task = await self._service.schedule_task(
                title=params.title,
                task_kind=params.task_kind,
                schedule=spec,
                description=params.description,
                priority=params.priority,
                payload=params.payload,
                retry_policy=retry_policy,
                permission_scope=params.permission_scope,
                approved=False,
                user_configured=True,
            )
            next_str = task.next_run_at.isoformat() if task.next_run_at else "none"
            return ProactiveToolOutput(
                action="schedule_task",
                allowed=True,
                status=task.status.value,
                summary=f"Scheduled '{task.title}' ({task.task_id}); next run at {next_str}.",
                data={"task": task.model_dump(mode="json")},
            )
        except (ProactiveError, ValueError) as exc:
            return ProactiveToolOutput(
                action="schedule_task",
                allowed=False,
                status="error",
                summary=str(exc),
            )


class ProactiveListTasksTool(_ProactiveToolBase):
    """List scheduled proactive tasks and return scheduler status."""

    def __init__(self, service: ProactiveService) -> None:
        super().__init__(
            service,
            ToolMetadata(
                name="proactive_list_tasks",
                description="List scheduled proactive tasks and inspect scheduler status.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            ListProactiveTasksInput,
        )

    async def execute(self, params: ListProactiveTasksInput) -> ProactiveToolOutput:
        tasks = await self._service.list_tasks(
            status=params.status,
            task_kind=params.task_kind,
            limit=params.limit,
        )
        snapshot = await self._service.get_status_snapshot()
        return ProactiveToolOutput(
            action="list_tasks",
            allowed=True,
            status="ok",
            summary=f"Found {len(tasks)} scheduled task(s); paused={snapshot.paused}.",
            data={
                "status_snapshot": snapshot.model_dump(mode="json"),
                "tasks": [t.model_dump(mode="json") for t in tasks],
            },
        )


class ProactiveManageTaskTool(_ProactiveToolBase):
    """Pause, resume, approve, or cancel scheduled tasks and global scheduler."""

    def __init__(self, service: ProactiveService) -> None:
        super().__init__(
            service,
            ToolMetadata(
                name="proactive_manage_task",
                description=(
                    "Pause, resume, approve, or cancel a scheduled task, or pause/resume "
                    "the global proactive scheduler."
                ),
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            ManageProactiveTaskInput,
        )

    async def execute(self, params: ManageProactiveTaskInput) -> ProactiveToolOutput:
        try:
            op = params.operation
            if op == "pause_scheduler":
                self._service.pause_scheduler()
                snap = await self._service.get_status_snapshot()
                return ProactiveToolOutput(
                    action=op,
                    allowed=True,
                    status="paused",
                    summary="Global proactive scheduler paused.",
                    data={"status_snapshot": snap.model_dump(mode="json")},
                )
            if op == "resume_scheduler":
                self._service.resume_scheduler()
                snap = await self._service.get_status_snapshot()
                return ProactiveToolOutput(
                    action=op,
                    allowed=True,
                    status="running",
                    summary="Global proactive scheduler resumed.",
                    data={"status_snapshot": snap.model_dump(mode="json")},
                )
            if not params.task_id:
                return ProactiveToolOutput(
                    action=op,
                    allowed=False,
                    status="error",
                    summary=f"Operation '{op}' requires task_id.",
                )
            if op == "pause_task":
                rec = await self._service.pause_task(params.task_id)
            elif op == "resume_task":
                rec = await self._service.resume_task(params.task_id)
            elif op == "approve_task":
                if not is_current_execution_approved():
                    return ProactiveToolOutput(
                        action=op,
                        allowed=False,
                        status="approval_required",
                        summary="Approving a scheduled task requires verified user approval.",
                    )
                rec = await self._service.approve_task(params.task_id)
            else:
                rec = await self._service.cancel_task(params.task_id)

            return ProactiveToolOutput(
                action=op,
                allowed=True,
                status=rec.status.value,
                summary=f"Task '{rec.task_id}' is now '{rec.status.value}'.",
                data={"task": rec.model_dump(mode="json")},
            )
        except ProactiveError as exc:
            return ProactiveToolOutput(
                action=params.operation,
                allowed=False,
                status="error",
                summary=str(exc),
            )


class ProactiveManageRulesTool(_ProactiveToolBase):
    """Create, list, enable, or disable user-configured automation rules."""

    def __init__(self, service: ProactiveService) -> None:
        super().__init__(
            service,
            ToolMetadata(
                name="proactive_manage_rules",
                description="Create, list, enable, or disable proactive automation rules.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            ManageAutomationRuleInput,
        )

    async def execute(self, params: ManageAutomationRuleInput) -> ProactiveToolOutput:
        try:
            op = params.operation
            if op == "list":
                rules = await self._service.list_rules(trigger_kind=params.trigger_kind)
                return ProactiveToolOutput(
                    action="list_rules",
                    allowed=True,
                    status="ok",
                    summary=f"Found {len(rules)} automation rule(s).",
                    data={"rules": [r.model_dump(mode="json") for r in rules]},
                )
            if op == "create":
                if not params.name or params.trigger_kind is None or params.action_kind is None:
                    return ProactiveToolOutput(
                        action="create_rule",
                        allowed=False,
                        status="error",
                        summary="Creating a rule requires name, trigger_kind, and action_kind.",
                    )
                rule = await self._service.create_rule(
                    name=params.name,
                    description=params.description,
                    trigger_kind=params.trigger_kind,
                    action_kind=params.action_kind,
                    condition=params.condition,
                    action_config=params.action_config,
                    cooldown_seconds=params.cooldown_seconds,
                )
                return ProactiveToolOutput(
                    action="create_rule",
                    allowed=True,
                    status="created",
                    summary=f"Created automation rule '{rule.name}' ({rule.rule_id}).",
                    data={"rule": rule.model_dump(mode="json")},
                )
            if not params.rule_id:
                return ProactiveToolOutput(
                    action=op,
                    allowed=False,
                    status="error",
                    summary=f"Operation '{op}' requires rule_id.",
                )
            updated = await self._service.set_rule_enabled(
                params.rule_id,
                enabled=(op == "enable"),
            )
            return ProactiveToolOutput(
                action=f"{op}_rule",
                allowed=True,
                status="enabled" if updated.enabled else "disabled",
                summary=f"Rule '{updated.rule_id}' enabled={updated.enabled}.",
                data={"rule": updated.model_dump(mode="json")},
            )
        except ProactiveError as exc:
            return ProactiveToolOutput(
                action=params.operation,
                allowed=False,
                status="error",
                summary=str(exc),
            )


class ProactiveListNotificationsTool(_ProactiveToolBase):
    """List proactive notifications and optional task run history."""

    def __init__(self, service: ProactiveService) -> None:
        super().__init__(
            service,
            ToolMetadata(
                name="proactive_list_notifications",
                description=(
                    "Inspect proactive notifications and scheduled task execution history."
                ),
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            ListProactiveNotificationsInput,
        )

    async def execute(self, params: ListProactiveNotificationsInput) -> ProactiveToolOutput:
        notifs = await self._service.notifications.list_notifications(
            status=params.status,
            limit=params.limit,
        )
        data: dict[str, Any] = {
            "notifications": [n.model_dump(mode="json") for n in notifs],
        }
        if params.include_runs:
            runs = await self._service.list_runs(task_id=params.task_id, limit=params.limit)
            data["runs"] = [r.model_dump(mode="json") for r in runs]
        return ProactiveToolOutput(
            action="list_notifications",
            allowed=True,
            status="ok",
            summary=f"Retrieved {len(notifs)} notification(s).",
            data=data,
        )


class ProactiveUpdateNotificationTool(_ProactiveToolBase):
    """Acknowledge, mark read, dismiss, or snooze a proactive notification."""

    def __init__(self, service: ProactiveService) -> None:
        super().__init__(
            service,
            ToolMetadata(
                name="proactive_update_notification",
                description=(
                    "Mark a proactive notification as read, acknowledged, dismissed, or snoozed."
                ),
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            UpdateProactiveNotificationInput,
        )

    async def execute(self, params: UpdateProactiveNotificationInput) -> ProactiveToolOutput:
        try:
            op = params.operation
            if op == "snooze":
                rec = await self._service.notifications.snooze(
                    params.notification_id,
                    minutes=params.snooze_minutes,
                )
            else:
                status_map = {
                    "read": NotificationStatus.READ,
                    "acknowledge": NotificationStatus.ACKNOWLEDGED,
                    "dismiss": NotificationStatus.DISMISSED,
                }
                rec = await self._service.notifications.mark_status(
                    params.notification_id,
                    status_map[op],
                )
            return ProactiveToolOutput(
                action=f"notification_{op}",
                allowed=True,
                status=rec.status.value,
                summary=f"Notification '{rec.notification_id}' is now '{rec.status.value}'.",
                data={"notification": rec.model_dump(mode="json")},
            )
        except ProactiveError as exc:
            return ProactiveToolOutput(
                action=params.operation,
                allowed=False,
                status="error",
                summary=str(exc),
            )


def create_proactive_tools(service: ProactiveService) -> tuple[_ProactiveToolBase, ...]:
    """Build all 6 Phase 15 proactive assistant tools."""
    return (
        ProactiveScheduleTaskTool(service),
        ProactiveListTasksTool(service),
        ProactiveManageTaskTool(service),
        ProactiveManageRulesTool(service),
        ProactiveListNotificationsTool(service),
        ProactiveUpdateNotificationTool(service),
    )


class CompileYamlWorkflowInput(StrictToolModel):
    """Input parameters for compiling a YAML workflow into a validated DAG."""

    yaml_text: str = Field(min_length=1, max_length=20000)
    register_workflow: bool = False


class DispatchSection7EventInput(StrictToolModel):
    """Input parameters for dispatching an event through ProactiveSection7Runner."""

    event_type: str = Field(default="manual", min_length=1, max_length=64)
    timestamp: str | None = Field(default=None, max_length=64)
    file_path: str | None = Field(default=None, max_length=1000)
    text: str | None = Field(default=None, max_length=10000)
    hotkey: str | None = Field(default=None, max_length=64)
    mode: str | None = Field(default=None, max_length=64)
    context: dict[str, Any] = Field(default_factory=dict)
    ingest_text: str | None = Field(default=None, max_length=10000)
    ingest_source: str = Field(default="chat", min_length=1, max_length=64)


class IngestFollowUpCommitmentsInput(StrictToolModel):
    """Input parameters for extracting and tracking commitments from text."""

    text: str = Field(min_length=1, max_length=10000)
    source: str = Field(default="chat", min_length=1, max_length=64)


class ListFollowUpNudgesInput(StrictToolModel):
    """Input parameters for collecting due or approaching follow-up nudges."""

    lead_hours: int = Field(default=24, ge=0, le=720)


class CompileYamlWorkflowTool(_ProactiveToolBase):
    """Compile and validate a Section 7 YAML workflow definition."""

    def __init__(self, runner: Any) -> None:
        super().__init__(
            runner,
            ToolMetadata(
                name="compile_yaml_workflow",
                description="Parse and compile a YAML workflow DAG and optionally register it.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            CompileYamlWorkflowInput,
        )

    async def execute(self, params: CompileYamlWorkflowInput) -> ProactiveToolOutput:
        from aura.workflows.yaml_builder import YamlWorkflowError, compile_workflow_yaml

        try:
            compiled = compile_workflow_yaml(params.yaml_text)
        except YamlWorkflowError as exc:
            return ProactiveToolOutput(
                action="compile_yaml_workflow",
                allowed=False,
                status="invalid_yaml",
                summary=str(exc),
            )
        should_reg = bool(params.register_workflow and self._service is not None)
        if should_reg:
            self._service.register_workflow(compiled)
        wf_name = compiled.definition.name
        wf_id = compiled.definition.workflow_id
        return ProactiveToolOutput(
            action="compile_yaml_workflow",
            allowed=True,
            status="compiled",
            summary=f"Compiled workflow '{wf_name}' ({wf_id}).",
            data={
                "workflow_id": wf_id,
                "name": wf_name,
                "step_ids": [s.step_id for s in compiled.definition.topological_order()],
                "registered": should_reg,
            },
        )


class DispatchSection7EventTool(_ProactiveToolBase):
    """Dispatch an event through ProactiveSection7Runner."""

    def __init__(self, runner: Any) -> None:
        super().__init__(
            runner,
            ToolMetadata(
                name="dispatch_section7_event",
                description="Evaluate triggers, run YAML workflows, and collect nudges.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            DispatchSection7EventInput,
        )

    async def execute(self, params: DispatchSection7EventInput) -> ProactiveToolOutput:
        from datetime import UTC, datetime

        ts = datetime.fromisoformat(params.timestamp) if params.timestamp else datetime.now(UTC)
        event: dict[str, Any] = {
            "event_type": params.event_type,
            "timestamp": ts,
        }
        if params.file_path is not None:
            event["file_path"] = params.file_path
        if params.text is not None:
            event["text"] = params.text
        if params.hotkey is not None:
            event["hotkey"] = params.hotkey
        if params.mode is not None:
            event["mode"] = params.mode

        report = await self._service.dispatch_event(
            event,
            context=dict(params.context),
            ingest_text=params.ingest_text,
            ingest_source=params.ingest_source,
        )
        return ProactiveToolOutput(
            action="dispatch_section7_event",
            allowed=True,
            status="dispatched",
            summary=(
                f"Matched {len(report.matched_triggers)} trigger(s), "
                f"ran {len(report.workflow_outcomes)} workflow(s), "
                f"surfaced {len(report.nudges)} nudge(s)."
            ),
            data={
                "matched_triggers": [m.trigger_id for m in report.matched_triggers],
                "workflow_statuses": [
                    {"workflow_id": w.workflow_id, "status": w.status}
                    for w in report.workflow_outcomes
                ],
                "nudge_count": len(report.nudges),
            },
        )


class IngestFollowUpCommitmentsTool(_ProactiveToolBase):
    """Extract and persist follow-up commitments from chat or note text."""

    def __init__(self, tracker: Any) -> None:
        super().__init__(
            tracker,
            ToolMetadata(
                name="ingest_follow_up_commitments",
                description="Extract commitments with deadlines and store them in FollowUpTracker.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            IngestFollowUpCommitmentsInput,
        )

    async def execute(self, params: IngestFollowUpCommitmentsInput) -> ProactiveToolOutput:
        created = self._service.ingest_text(params.text, source=params.source)
        return ProactiveToolOutput(
            action="ingest_follow_up_commitments",
            allowed=True,
            status="ingested",
            summary=f"Tracked {len(created)} follow-up commitment(s).",
            data={
                "commitments": [
                    {
                        "commitment_id": c.commitment_id,
                        "text": c.text,
                        "due_at": c.due_at.isoformat(),
                    }
                    for c in created
                ]
            },
        )


class ListFollowUpNudgesTool(_ProactiveToolBase):
    """Collect due or approaching follow-up nudges from FollowUpTracker."""

    def __init__(self, tracker: Any) -> None:
        super().__init__(
            tracker,
            ToolMetadata(
                name="list_follow_up_nudges",
                description="List due or approaching follow-up nudges.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            ListFollowUpNudgesInput,
        )

    async def execute(self, params: ListFollowUpNudgesInput) -> ProactiveToolOutput:
        from datetime import timedelta

        nudges = self._service.collect_due_nudges(lead_window=timedelta(hours=params.lead_hours))
        return ProactiveToolOutput(
            action="list_follow_up_nudges",
            allowed=True,
            status="ok",
            summary=f"Found {len(nudges)} active follow-up nudge(s).",
            data={
                "nudges": [
                    {
                        "commitment_id": n.commitment_id,
                        "text": n.text,
                        "minutes_remaining": n.minutes_remaining,
                        "overdue": n.overdue,
                        "message": n.message,
                    }
                    for n in nudges
                ]
            },
        )


def create_section7_proactive_tools(runner: Any, tracker: Any) -> tuple[_ProactiveToolBase, ...]:
    """Build Section 7 tools for YAML workflows, event dispatch, and follow-up nudges."""
    return (
        CompileYamlWorkflowTool(runner),
        DispatchSection7EventTool(runner),
        IngestFollowUpCommitmentsTool(tracker),
        ListFollowUpNudgesTool(tracker),
    )
