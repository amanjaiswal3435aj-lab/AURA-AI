"""Phase 15 Proactive Personal Assistant scheduler, queue, rules, and monitoring."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from aura.core.event_bus import EventBus, EventBusState
from aura.proactive.contracts import (
    AutomationActionKind,
    AutomationRuleRecord,
    AutomationTriggerKind,
    NotificationKind,
    NotificationSeverity,
    NotificationStatus,
    ProactiveConfig,
    ProactiveRetryPolicy,
    ProactiveRuleTriggeredEvent,
    ProactiveRunRecord,
    ProactiveRunStatus,
    ProactiveTaskKind,
    ProactiveTaskRecord,
    ProactiveTaskStatus,
    ProactiveTaskStatusEvent,
    ScheduleKind,
    SchedulerStatusSnapshot,
    ScheduleSpec,
)
from aura.proactive.exceptions import (
    ProactiveNotFoundError,
    ProactivePermissionError,
    ProactiveStateError,
    ProactiveValidationError,
)
from aura.proactive.notifications import NotificationEngine
from aura.proactive.repository import ProactiveRepository
from aura.proactive.rules import rule_is_ready, rule_matches_context
from aura.proactive.schedule import compute_next_run, ensure_utc
from aura.storage.database import DatabaseManager
from aura.tools.contracts import ToolRiskLevel

logger = logging.getLogger(__name__)

TaskHandler = Callable[[ProactiveTaskRecord, datetime], Awaitable[dict[str, Any]]]
WorkflowTriggerFunc = Callable[[str, dict[str, Any], bool], Awaitable[dict[str, Any]]]
ClockFunc = Callable[[], datetime]


def _default_clock() -> datetime:
    return datetime.now(UTC)


def _is_path_within_approved(path: Path, approved_dirs: tuple[Path, ...]) -> bool:
    if not approved_dirs:
        return True
    resolved = path.resolve()
    for root in approved_dirs:
        root_resolved = root.resolve()
        if resolved == root_resolved or root_resolved in resolved.parents:
            return True
    return False


class ProactiveService:
    """User-configured, visible, persistent scheduler and proactive assistant service.

    Implements ``LifecycleComponent`` cleanly. Background activity is strictly
    opt-in, persisted in SQLite, visible via status/run/notification queries,
    and enforces permission and approval boundaries before executing actions.
    """

    def __init__(
        self,
        db: DatabaseManager,
        config: ProactiveConfig | None = None,
        *,
        event_bus: EventBus | None = None,
        approved_directories: Sequence[Path] = (),
        workflow_trigger: WorkflowTriggerFunc | None = None,
        clock: ClockFunc = _default_clock,
    ) -> None:
        self._db = db
        self._config = config or ProactiveConfig()
        self._event_bus = event_bus
        self._approved_directories = tuple(Path(p) for p in approved_directories)
        self._workflow_trigger = workflow_trigger
        self._clock = clock

        self._repository = ProactiveRepository(db)
        self._notifications = NotificationEngine(
            self._repository,
            self._config,
            event_bus=event_bus,
        )

        self._running = False
        self._paused = False
        self._loop_task: asyncio.Task[None] | None = None
        self._semaphore = asyncio.Semaphore(self._config.max_concurrent_runs)
        self._active_tasks: dict[str, asyncio.Task[ProactiveRunRecord]] = {}
        self._last_tick_at: datetime | None = None
        self._handlers: dict[ProactiveTaskKind, TaskHandler] = {}
        self._register_default_handlers()

    @property
    def name(self) -> str:
        """Return unique application lifecycle component name."""
        return "proactive_service"

    @property
    def config(self) -> ProactiveConfig:
        """Return immutable proactive assistant configuration."""
        return self._config

    @property
    def repository(self) -> ProactiveRepository:
        """Return underlying SQLite proactive repository."""
        return self._repository

    @property
    def notifications(self) -> NotificationEngine:
        """Return the user-visible notification engine."""
        return self._notifications

    @property
    def is_running(self) -> bool:
        """Return whether the proactive service lifecycle is active."""
        return self._running

    @property
    def is_paused(self) -> bool:
        """Return whether scheduler dispatching is globally paused."""
        return self._paused

    def register_handler(self, task_kind: ProactiveTaskKind, handler: TaskHandler) -> None:
        """Register or override an async execution handler for a task kind."""
        self._handlers[task_kind] = handler

    async def start(self) -> None:
        """Recover interrupted runs and optionally start the polling loop."""
        if self._running:
            return
        now = ensure_utc(self._clock())
        recovered = await self._repository.recover_interrupted_on_startup(now=now)
        if recovered:
            logger.info("ProactiveService recovered %d interrupted run(s) on startup.", recovered)
        self._running = True
        if self._config.enabled and self._config.start_background_loop:
            self._loop_task = asyncio.create_task(self._poll_loop(), name="aura-proactive-loop")

    async def stop(self) -> None:
        """Stop the polling loop and cancel any in-flight task runs cleanly."""
        self._running = False
        if self._loop_task is not None:
            self._loop_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._loop_task
            self._loop_task = None

        active = list(self._active_tasks.values())
        for task_handle in active:
            task_handle.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        self._active_tasks.clear()

    async def _poll_loop(self) -> None:
        while self._running:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("ProactiveService poll tick failed.")
            await asyncio.sleep(self._config.poll_interval_seconds)

    def pause_scheduler(self) -> None:
        """Pause dispatching of due tasks without deleting schedules."""
        self._paused = True

    def resume_scheduler(self) -> None:
        """Resume dispatching of due tasks."""
        self._paused = False

    async def get_status_snapshot(self) -> SchedulerStatusSnapshot:
        """Return a transparent operational snapshot of scheduled work."""
        tasks = await self._repository.list_tasks(limit=1000)
        unread = await self._repository.list_notifications(
            status=NotificationStatus.UNREAD,
            limit=1000,
        )
        return SchedulerStatusSnapshot(
            running=self._running,
            paused=self._paused,
            background_loop_active=(self._loop_task is not None and not self._loop_task.done()),
            active_task_ids=tuple(sorted(self._active_tasks.keys())),
            scheduled_count=sum(1 for t in tasks if t.status is ProactiveTaskStatus.SCHEDULED),
            queued_count=sum(1 for t in tasks if t.status is ProactiveTaskStatus.QUEUED),
            paused_count=sum(1 for t in tasks if t.status is ProactiveTaskStatus.PAUSED),
            awaiting_approval_count=sum(
                1 for t in tasks if t.status is ProactiveTaskStatus.AWAITING_APPROVAL
            ),
            unread_notification_count=len(unread),
            last_tick_at=self._last_tick_at,
        )

    async def schedule_task(
        self,
        *,
        title: str,
        task_kind: ProactiveTaskKind,
        schedule: ScheduleSpec,
        description: str = "",
        priority: int = 50,
        payload: dict[str, Any] | None = None,
        retry_policy: ProactiveRetryPolicy | None = None,
        permission_scope: ToolRiskLevel = ToolRiskLevel.READ_ONLY,
        requires_approval: bool | None = None,
        approved: bool = False,
        user_configured: bool = True,
        notify_on_complete: bool = True,
        notify_on_failure: bool = True,
        now: datetime | None = None,
    ) -> ProactiveTaskRecord:
        """Create and persist a user-configured scheduled task."""
        if self._config.require_explicit_user_configuration and not user_configured:
            raise ProactivePermissionError(
                "Hidden or non-user-configured background tasks are not permitted."
            )

        ts = ensure_utc(now) if now is not None else ensure_utc(self._clock())
        effective_requires_approval = (
            requires_approval
            if requires_approval is not None
            else (
                self._config.require_approval_for_write_scopes
                and permission_scope is not ToolRiskLevel.READ_ONLY
            )
        )
        next_run = compute_next_run(schedule, after=ts, run_count=0, include_exact=True)
        if next_run is None:
            raise ProactiveValidationError(
                "Schedule does not produce any future execution timestamp."
            )

        record = ProactiveTaskRecord(
            task_id=f"tsk_{uuid4().hex[:16]}",
            title=title.strip(),
            description=description.strip(),
            task_kind=task_kind,
            status=ProactiveTaskStatus.SCHEDULED,
            priority=priority,
            schedule=schedule,
            retry_policy=retry_policy or self._config.default_retry_policy,
            payload=dict(payload or {}),
            permission_scope=permission_scope,
            requires_approval=effective_requires_approval,
            approved=approved,
            user_configured=user_configured,
            notify_on_complete=notify_on_complete,
            notify_on_failure=notify_on_failure,
            next_run_at=next_run,
            created_at=ts,
            updated_at=ts,
        )
        await self._repository.create_task(record)
        await self._publish_task_status(record, summary="Task scheduled.")
        return record

    async def get_task(self, task_id: str) -> ProactiveTaskRecord:
        return await self._repository.get_task(task_id)

    async def list_tasks(
        self,
        *,
        status: ProactiveTaskStatus | None = None,
        task_kind: ProactiveTaskKind | None = None,
        limit: int = 100,
    ) -> tuple[ProactiveTaskRecord, ...]:
        return await self._repository.list_tasks(
            status=status,
            task_kind=task_kind,
            limit=limit,
        )

    async def list_runs(
        self,
        *,
        task_id: str | None = None,
        limit: int = 50,
    ) -> tuple[ProactiveRunRecord, ...]:
        return await self._repository.list_runs(task_id=task_id, limit=limit)

    async def pause_task(
        self,
        task_id: str,
        *,
        now: datetime | None = None,
    ) -> ProactiveTaskRecord:
        """Pause a scheduled or awaiting-approval task."""
        ts = ensure_utc(now) if now is not None else ensure_utc(self._clock())
        task = await self._repository.get_task(task_id)
        if task.status in (ProactiveTaskStatus.COMPLETED, ProactiveTaskStatus.CANCELLED):
            raise ProactiveStateError(
                f"Cannot pause task '{task_id}' in terminal state '{task.status.value}'."
            )
        updated = task.model_copy(update={"status": ProactiveTaskStatus.PAUSED, "updated_at": ts})
        await self._repository.update_task(updated)
        await self._publish_task_status(updated, summary="Task paused by user.")
        return updated

    async def resume_task(
        self,
        task_id: str,
        *,
        now: datetime | None = None,
    ) -> ProactiveTaskRecord:
        """Resume a paused task and recompute next_run_at if needed."""
        ts = ensure_utc(now) if now is not None else ensure_utc(self._clock())
        task = await self._repository.get_task(task_id)
        if task.status is not ProactiveTaskStatus.PAUSED:
            raise ProactiveStateError(f"Task '{task_id}' is '{task.status.value}', not paused.")
        next_run = task.next_run_at
        if next_run is None or (task.schedule.kind is not ScheduleKind.ONCE and next_run < ts):
            next_run = compute_next_run(
                task.schedule,
                after=ts,
                run_count=task.run_count,
                include_exact=True,
            )
        updated = task.model_copy(
            update={
                "status": ProactiveTaskStatus.SCHEDULED,
                "next_run_at": next_run,
                "updated_at": ts,
            }
        )
        await self._repository.update_task(updated)
        await self._publish_task_status(updated, summary="Task resumed by user.")
        return updated

    async def approve_task(
        self,
        task_id: str,
        *,
        now: datetime | None = None,
    ) -> ProactiveTaskRecord:
        """Grant explicit user approval for a permission-gated scheduled task."""
        ts = ensure_utc(now) if now is not None else ensure_utc(self._clock())
        task = await self._repository.get_task(task_id)
        if task.status in (ProactiveTaskStatus.COMPLETED, ProactiveTaskStatus.CANCELLED):
            raise ProactiveStateError(
                f"Cannot approve task '{task_id}' in terminal state '{task.status.value}'."
            )
        next_status = (
            ProactiveTaskStatus.SCHEDULED
            if task.status is ProactiveTaskStatus.AWAITING_APPROVAL
            else task.status
        )
        next_run = task.next_run_at or ts
        updated = task.model_copy(
            update={
                "approved": True,
                "status": next_status,
                "next_run_at": next_run,
                "updated_at": ts,
            }
        )
        await self._repository.update_task(updated)
        await self._publish_task_status(updated, summary="Task approved by user.")
        return updated

    async def cancel_task(
        self,
        task_id: str,
        *,
        now: datetime | None = None,
    ) -> ProactiveTaskRecord:
        """Cancel a scheduled or currently running task cleanly."""
        ts = ensure_utc(now) if now is not None else ensure_utc(self._clock())
        await self._repository.get_task(task_id)

        active_handle = self._active_tasks.get(task_id)
        if active_handle is not None and not active_handle.done():
            active_handle.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await active_handle

        refreshed = await self._repository.get_task(task_id)
        updated = refreshed.model_copy(
            update={
                "status": ProactiveTaskStatus.CANCELLED,
                "next_run_at": None,
                "updated_at": ts,
            }
        )
        await self._repository.update_task(updated)
        await self._publish_task_status(updated, summary="Task cancelled by user.")
        return updated

    async def create_rule(
        self,
        *,
        name: str,
        trigger_kind: AutomationTriggerKind,
        action_kind: AutomationActionKind,
        description: str = "",
        condition: dict[str, Any] | None = None,
        action_config: dict[str, Any] | None = None,
        cooldown_seconds: int = 0,
        enabled: bool = True,
        now: datetime | None = None,
    ) -> AutomationRuleRecord:
        """Create and persist a user-configured automation rule."""
        ts = ensure_utc(now) if now is not None else ensure_utc(self._clock())
        rule = AutomationRuleRecord(
            rule_id=f"rul_{uuid4().hex[:16]}",
            name=name.strip(),
            description=description.strip(),
            trigger_kind=trigger_kind,
            enabled=enabled,
            condition=dict(condition or {}),
            action_kind=action_kind,
            action_config=dict(action_config or {}),
            cooldown_seconds=cooldown_seconds,
            created_at=ts,
            updated_at=ts,
        )
        return await self._repository.create_rule(rule)

    async def set_rule_enabled(
        self,
        rule_id: str,
        enabled: bool,
        *,
        now: datetime | None = None,
    ) -> AutomationRuleRecord:
        ts = ensure_utc(now) if now is not None else ensure_utc(self._clock())
        rule = await self._repository.get_rule(rule_id)
        updated = rule.model_copy(update={"enabled": enabled, "updated_at": ts})
        return await self._repository.update_rule(updated)

    async def list_rules(
        self,
        *,
        trigger_kind: AutomationTriggerKind | None = None,
        enabled_only: bool = False,
    ) -> tuple[AutomationRuleRecord, ...]:
        return await self._repository.list_rules(
            trigger_kind=trigger_kind,
            enabled_only=enabled_only,
        )

    async def evaluate_rules(
        self,
        trigger_kind: AutomationTriggerKind,
        context: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> tuple[AutomationRuleRecord, ...]:
        """Evaluate matching user-configured rules and execute their actions."""
        ts = ensure_utc(now) if now is not None else ensure_utc(self._clock())
        rules = await self._repository.list_rules(
            trigger_kind=trigger_kind,
            enabled_only=True,
        )
        triggered: list[AutomationRuleRecord] = []
        for rule in rules:
            if not rule_is_ready(rule, now=ts):
                continue
            if not rule_matches_context(rule, context):
                continue

            await self._execute_rule_action(rule, context, ts)
            updated = rule.model_copy(
                update={
                    "last_triggered_at": ts,
                    "trigger_count": rule.trigger_count + 1,
                    "updated_at": ts,
                }
            )
            await self._repository.update_rule(updated)
            triggered.append(updated)

            if self._event_bus is not None and self._event_bus.state is EventBusState.RUNNING:
                await self._event_bus.publish(
                    ProactiveRuleTriggeredEvent(
                        rule_id=updated.rule_id,
                        rule_name=updated.name,
                        trigger_kind=updated.trigger_kind.value,
                        action_kind=updated.action_kind.value,
                        details={"context": context},
                    )
                )
        return tuple(triggered)

    async def _execute_rule_action(
        self,
        rule: AutomationRuleRecord,
        context: dict[str, Any],
        now: datetime,
    ) -> None:
        cfg = rule.action_config
        if rule.action_kind is AutomationActionKind.NOTIFY:
            title = str(cfg.get("title") or f"Rule triggered: {rule.name}")
            body = str(
                cfg.get("body")
                or f"Automation rule '{rule.name}' matched trigger '{rule.trigger_kind.value}'."
            )
            severity_raw = str(cfg.get("severity", NotificationSeverity.INFO.value))
            try:
                severity = NotificationSeverity(severity_raw)
            except ValueError:
                logger.warning(
                    "Invalid notification severity '%s' on rule '%s'; defaulting to info.",
                    severity_raw,
                    rule.rule_id,
                )
                severity = NotificationSeverity.INFO
            raw_task_id = context.get("task_id")
            linked_task_id: str | None = None
            if isinstance(raw_task_id, str) and raw_task_id:
                try:
                    await self._repository.get_task(raw_task_id)
                    linked_task_id = raw_task_id
                except ProactiveNotFoundError:
                    linked_task_id = None
            await self._notifications.notify(
                kind=NotificationKind.RULE_TRIGGERED,
                title=title,
                body=body,
                severity=severity,
                rule_id=rule.rule_id,
                task_id=linked_task_id,
                metadata={"context": context},
                now=now,
            )
        elif rule.action_kind is AutomationActionKind.TRIGGER_TASK:
            target_task_id = cfg.get("target_task_id")
            if isinstance(target_task_id, str) and target_task_id:
                try:
                    target = await self._repository.get_task(target_task_id)
                except ProactiveNotFoundError:
                    logger.warning(
                        "Rule '%s' references missing target task '%s'; skipping trigger.",
                        rule.rule_id,
                        target_task_id,
                    )
                    return
                if target.status is ProactiveTaskStatus.SCHEDULED:
                    requeued = target.model_copy(update={"next_run_at": now, "updated_at": now})
                    await self._repository.update_task(requeued)
        elif rule.action_kind is AutomationActionKind.TRIGGER_WORKFLOW:
            workflow_id = str(cfg.get("workflow_id", "")).strip()
            approved = False
            if not approved:
                await self._notifications.notify(
                    kind=NotificationKind.APPROVAL_REQUIRED,
                    title=f"Approval needed for workflow '{workflow_id or rule.name}'",
                    body=(
                        f"Rule '{rule.name}' requested workflow '{workflow_id}' "
                        "but explicit approval is required."
                    ),
                    severity=NotificationSeverity.WARNING,
                    rule_id=rule.rule_id,
                    now=now,
                )
                return
            if self._workflow_trigger is not None and workflow_id:
                await self._workflow_trigger(
                    workflow_id,
                    dict(cfg.get("parameters") or {}),
                    False,
                )

    async def tick(self, *, now: datetime | None = None) -> tuple[ProactiveRunRecord, ...]:
        """Run one deterministic scheduling pass over due tasks and snoozed alerts."""
        ts = ensure_utc(now) if now is not None else ensure_utc(self._clock())
        self._last_tick_at = ts

        await self._notifications.wake_due_snoozed(now=ts)

        if not self._config.enabled or self._paused:
            return ()

        due_tasks = await self._repository.list_due_tasks(
            as_of=ts,
            limit=self._config.max_concurrent_runs * 2,
        )
        if not due_tasks:
            return ()

        launched: list[asyncio.Task[ProactiveRunRecord]] = []
        for task in due_tasks:
            if task.task_id in self._active_tasks:
                continue
            handle = asyncio.create_task(
                self._execute_task_with_slot(task, ts),
                name=f"aura-proactive-{task.task_id}",
            )
            self._active_tasks[task.task_id] = handle
            launched.append(handle)

        if not launched:
            return ()

        results = await asyncio.gather(*launched, return_exceptions=True)
        completed_runs: list[ProactiveRunRecord] = []
        for item in results:
            if isinstance(item, ProactiveRunRecord):
                completed_runs.append(item)
        return tuple(completed_runs)

    async def _execute_task_with_slot(
        self,
        task: ProactiveTaskRecord,
        scheduled_now: datetime,
    ) -> ProactiveRunRecord:
        try:
            async with self._semaphore:
                return await self._execute_single_task(task, scheduled_now)
        finally:
            self._active_tasks.pop(task.task_id, None)

    async def _execute_single_task(
        self,
        task: ProactiveTaskRecord,
        now: datetime,
    ) -> ProactiveRunRecord:
        run_id = f"prun_{uuid4().hex[:16]}"
        attempt = task.consecutive_failures + 1
        scheduled_for = task.next_run_at or now

        if task.requires_approval and not task.approved:
            blocked_run = ProactiveRunRecord(
                run_id=run_id,
                task_id=task.task_id,
                attempt=attempt,
                status=ProactiveRunStatus.AWAITING_APPROVAL,
                scheduled_for=scheduled_for,
                completed_at=now,
                summary_text="Execution paused pending explicit user approval.",
                created_at=now,
            )
            await self._repository.create_run(blocked_run)
            paused_task = task.model_copy(
                update={
                    "status": ProactiveTaskStatus.AWAITING_APPROVAL,
                    "updated_at": now,
                }
            )
            await self._repository.update_task(paused_task)
            await self._notifications.notify(
                kind=NotificationKind.APPROVAL_REQUIRED,
                title=f"Approval required: {task.title}",
                body=(
                    f"Scheduled task '{task.title}' (scope: {task.permission_scope.value}) "
                    "requires your approval before running."
                ),
                severity=NotificationSeverity.WARNING,
                task_id=task.task_id,
                run_id=run_id,
                now=now,
            )
            await self._publish_task_status(
                paused_task,
                run_id=run_id,
                summary="Awaiting user approval.",
            )
            return blocked_run

        running_task = task.model_copy(
            update={"status": ProactiveTaskStatus.RUNNING, "updated_at": now}
        )
        await self._repository.update_task(running_task)
        run = ProactiveRunRecord(
            run_id=run_id,
            task_id=task.task_id,
            attempt=attempt,
            status=ProactiveRunStatus.RUNNING,
            scheduled_for=scheduled_for,
            started_at=now,
            created_at=now,
        )
        await self._repository.create_run(run)
        await self._publish_task_status(running_task, run_id=run_id, summary="Task running.")

        handler = self._handlers.get(task.task_kind)
        if handler is None:
            return await self._handle_task_failure(
                task=task,
                run=run,
                attempt=attempt,
                error_text=f"No handler registered for task kind '{task.task_kind.value}'.",
                retryable=False,
                now=now,
            )

        try:
            output = await handler(running_task, now)
        except asyncio.CancelledError:
            cancelled_run = run.model_copy(
                update={
                    "status": ProactiveRunStatus.CANCELLED,
                    "completed_at": now,
                    "summary_text": "Execution cancelled.",
                }
            )
            await self._repository.update_run(cancelled_run)
            cancelled_task = task.model_copy(
                update={
                    "status": ProactiveTaskStatus.CANCELLED,
                    "next_run_at": None,
                    "updated_at": now,
                }
            )
            await self._repository.update_task(cancelled_task)
            raise
        except Exception as exc:
            retryable = not isinstance(exc, (ProactivePermissionError, ProactiveValidationError))
            return await self._handle_task_failure(
                task=task,
                run=run,
                attempt=attempt,
                error_text=f"{type(exc).__name__}: {exc}",
                retryable=retryable,
                now=now,
            )

        summary_text = str(output.get("summary") or f"Completed '{task.title}'.")
        succeeded_run = run.model_copy(
            update={
                "status": ProactiveRunStatus.SUCCEEDED,
                "completed_at": now,
                "output": output,
                "summary_text": summary_text,
            }
        )
        await self._repository.update_run(succeeded_run)

        new_run_count = task.run_count + 1
        next_run_at = compute_next_run(
            task.schedule,
            after=now,
            run_count=new_run_count,
            include_exact=False,
        )
        final_status = (
            ProactiveTaskStatus.SCHEDULED
            if next_run_at is not None
            else ProactiveTaskStatus.COMPLETED
        )
        updated_task = task.model_copy(
            update={
                "status": final_status,
                "last_run_at": now,
                "next_run_at": next_run_at,
                "run_count": new_run_count,
                "consecutive_failures": 0,
                "last_error": None,
                "updated_at": now,
            }
        )
        await self._repository.update_task(updated_task)

        if task.notify_on_complete and not output.get("notification_sent"):
            notif_kind = (
                NotificationKind.REMINDER
                if task.task_kind
                in (ProactiveTaskKind.ONE_TIME_REMINDER, ProactiveTaskKind.RECURRING_REMINDER)
                else NotificationKind.COMPLETION
            )
            await self._notifications.notify(
                kind=notif_kind,
                title=str(output.get("notification_title") or task.title),
                body=summary_text,
                severity=NotificationSeverity.INFO,
                task_id=task.task_id,
                run_id=run.run_id,
                metadata={"task_kind": task.task_kind.value},
                now=now,
            )

        await self._publish_task_status(
            updated_task,
            run_id=run.run_id,
            summary=summary_text,
        )
        await self.evaluate_rules(
            AutomationTriggerKind.TASK_COMPLETED,
            {
                "task_id": task.task_id,
                "task_kind": task.task_kind.value,
                "priority": task.priority,
                "summary": summary_text,
                "tags": tuple(task.payload.get("tags", ())),
            },
            now=now,
        )
        return succeeded_run

    async def _handle_task_failure(
        self,
        *,
        task: ProactiveTaskRecord,
        run: ProactiveRunRecord,
        attempt: int,
        error_text: str,
        retryable: bool,
        now: datetime,
    ) -> ProactiveRunRecord:
        failed_run = run.model_copy(
            update={
                "status": ProactiveRunStatus.FAILED,
                "completed_at": now,
                "error": error_text,
                "summary_text": f"Attempt {attempt} failed: {error_text}",
            }
        )
        await self._repository.update_run(failed_run)

        can_retry = retryable and attempt < task.retry_policy.max_attempts
        if can_retry:
            delay_seconds = task.retry_policy.delay_for_retry(attempt)
            retry_at = now + timedelta(seconds=delay_seconds)
            retrying_task = task.model_copy(
                update={
                    "status": ProactiveTaskStatus.SCHEDULED,
                    "next_run_at": retry_at,
                    "consecutive_failures": attempt,
                    "last_error": error_text,
                    "updated_at": now,
                }
            )
            await self._repository.update_task(retrying_task)
            await self._publish_task_status(
                retrying_task,
                run_id=run.run_id,
                summary=f"Retry scheduled in {delay_seconds:g}s (attempt {attempt + 1}).",
                error=error_text,
            )
            return failed_run

        if task.schedule.kind is ScheduleKind.ONCE:
            final_status = ProactiveTaskStatus.FAILED
            next_run = None
        else:
            next_run = compute_next_run(
                task.schedule,
                after=now,
                run_count=task.run_count,
                include_exact=False,
            )
            final_status = (
                ProactiveTaskStatus.SCHEDULED
                if next_run is not None
                else ProactiveTaskStatus.FAILED
            )

        updated_task = task.model_copy(
            update={
                "status": final_status,
                "last_run_at": now,
                "next_run_at": next_run,
                "consecutive_failures": 0 if next_run is not None else attempt,
                "last_error": error_text,
                "updated_at": now,
            }
        )
        await self._repository.update_task(updated_task)

        if task.notify_on_failure:
            await self._notifications.notify(
                kind=NotificationKind.FAILURE,
                title=f"Scheduled task failed: {task.title}",
                body=f"Task '{task.title}' failed after {attempt} attempt(s): {error_text}",
                severity=NotificationSeverity.ERROR,
                task_id=task.task_id,
                run_id=run.run_id,
                metadata={"attempts": attempt},
                now=now,
            )

        await self._publish_task_status(
            updated_task,
            run_id=run.run_id,
            summary=f"Task failed after {attempt} attempt(s).",
            error=error_text,
        )
        await self.evaluate_rules(
            AutomationTriggerKind.TASK_FAILED,
            {
                "task_id": task.task_id,
                "task_kind": task.task_kind.value,
                "priority": task.priority,
                "error": error_text,
                "attempts": attempt,
                "tags": tuple(task.payload.get("tags", ())),
            },
            now=now,
        )
        return failed_run

    async def _publish_task_status(
        self,
        task: ProactiveTaskRecord,
        *,
        run_id: str | None = None,
        summary: str = "",
        error: str | None = None,
    ) -> None:
        if self._event_bus is not None and self._event_bus.state is EventBusState.RUNNING:
            await self._event_bus.publish(
                ProactiveTaskStatusEvent(
                    task_id=task.task_id,
                    title=task.title,
                    task_kind=task.task_kind.value,
                    status=task.status.value,
                    run_id=run_id,
                    summary=summary,
                    error=error,
                )
            )

    def _register_default_handlers(self) -> None:
        self._handlers[ProactiveTaskKind.ONE_TIME_REMINDER] = self._handle_reminder
        self._handlers[ProactiveTaskKind.RECURRING_REMINDER] = self._handle_reminder
        self._handlers[ProactiveTaskKind.DAILY_PLAN] = self._handle_daily_plan
        self._handlers[ProactiveTaskKind.CALENDAR_NOTIFICATION] = self._handle_calendar_notification
        self._handlers[ProactiveTaskKind.STUDY_SCHEDULE] = self._handle_study_schedule
        self._handlers[ProactiveTaskKind.PROJECT_CHECK] = self._handle_project_check
        self._handlers[ProactiveTaskKind.PERIODIC_SUMMARY] = self._handle_periodic_summary
        self._handlers[ProactiveTaskKind.DEADLINE_MONITOR] = self._handle_deadline_monitor
        self._handlers[ProactiveTaskKind.SCHEDULED_WORKFLOW] = self._handle_scheduled_workflow
        self._handlers[ProactiveTaskKind.CUSTOM_RULE_ACTION] = self._handle_custom_rule_action

    async def _handle_reminder(
        self,
        task: ProactiveTaskRecord,
        now: datetime,
    ) -> dict[str, Any]:
        message = str(task.payload.get("message") or task.description or task.title)
        return {
            "kind": "reminder",
            "message": message,
            "triggered_at": now.isoformat(),
            "notification_title": f"Reminder: {task.title}",
            "summary": message,
        }

    async def _handle_daily_plan(
        self,
        task: ProactiveTaskRecord,
        now: datetime,
    ) -> dict[str, Any]:
        horizon = now + timedelta(hours=24)
        scheduled = await self._repository.list_tasks(
            status=ProactiveTaskStatus.SCHEDULED,
            limit=200,
        )
        upcoming = [
            {
                "task_id": item.task_id,
                "title": item.title,
                "kind": item.task_kind.value,
                "next_run_at": item.next_run_at.isoformat() if item.next_run_at else None,
            }
            for item in scheduled
            if item.task_id != task.task_id
            and item.next_run_at is not None
            and now <= item.next_run_at <= horizon
        ]
        focus_items = list(task.payload.get("focus_items") or [])
        summary = f"Daily plan: {len(upcoming)} scheduled item(s) in the next 24h" + (
            f", {len(focus_items)} focus goal(s)." if focus_items else "."
        )
        return {
            "kind": "daily_plan",
            "upcoming_tasks": upcoming,
            "focus_items": focus_items,
            "summary": summary,
        }

    async def _handle_calendar_notification(
        self,
        task: ProactiveTaskRecord,
        now: datetime,
    ) -> dict[str, Any]:
        events = list(task.payload.get("events") or [])
        lead_minutes = int(task.payload.get("lead_minutes", 15))
        alerts: list[dict[str, Any]] = []
        for ev in events:
            raw_start = ev.get("start_at")
            if not isinstance(raw_start, str):
                continue
            try:
                start_dt = ensure_utc(datetime.fromisoformat(raw_start))
            except ValueError:
                logger.warning("Skipping calendar event with invalid start_at: %r", raw_start)
                continue
            mins_until = (start_dt - now).total_seconds() / 60.0
            if 0.0 <= mins_until <= lead_minutes:
                ev_title = str(ev.get("title") or "Upcoming calendar event")
                alerts.append(
                    {
                        "title": ev_title,
                        "start_at": start_dt.isoformat(),
                        "minutes_until": round(mins_until, 1),
                    }
                )
                await self._notifications.notify(
                    kind=NotificationKind.CALENDAR_ALERT,
                    title=f"Calendar: {ev_title}",
                    body=f"Starts in {max(0, round(mins_until))} minute(s).",
                    severity=NotificationSeverity.INFO,
                    task_id=task.task_id,
                    metadata={"event": ev},
                    now=now,
                )
                await self.evaluate_rules(
                    AutomationTriggerKind.CALENDAR_EVENT_SOON,
                    {
                        "task_id": task.task_id,
                        "task_kind": task.task_kind.value,
                        "event_title": ev_title,
                        "minutes_remaining": mins_until,
                    },
                    now=now,
                )
        return {
            "kind": "calendar_notification",
            "alerts_sent": len(alerts),
            "alerts": alerts,
            "notification_sent": bool(alerts),
            "summary": f"Checked {len(events)} calendar event(s); sent {len(alerts)} alert(s).",
        }

    async def _handle_study_schedule(
        self,
        task: ProactiveTaskRecord,
        now: datetime,
    ) -> dict[str, Any]:
        subject = str(task.payload.get("subject") or task.title)
        duration_min = int(task.payload.get("duration_minutes", 45))
        topics = list(task.payload.get("topics") or [])
        topic_text = f" Topics: {', '.join(str(t) for t in topics)}." if topics else ""
        summary = f"Study block ({duration_min} min): {subject}.{topic_text}"
        return {
            "kind": "study_schedule",
            "subject": subject,
            "duration_minutes": duration_min,
            "topics": topics,
            "started_at": now.isoformat(),
            "summary": summary,
        }

    async def _handle_project_check(
        self,
        task: ProactiveTaskRecord,
        now: datetime,
    ) -> dict[str, Any]:
        raw_paths = list(task.payload.get("paths") or [])
        checked: list[dict[str, Any]] = []
        for raw in raw_paths:
            p = Path(str(raw))
            if not _is_path_within_approved(p, self._approved_directories):
                raise ProactivePermissionError(
                    f"Project check path '{p}' is outside approved directories."
                )
            checked.append(
                {
                    "path": str(p),
                    "exists": p.exists(),
                    "is_dir": p.is_dir(),
                }
            )
        missing = [item["path"] for item in checked if not item["exists"]]
        checklist = list(task.payload.get("checklist") or [])
        summary = (
            f"Project check '{task.title}': {len(checked)} path(s) checked "
            f"({len(missing)} missing), {len(checklist)} checklist item(s)."
        )
        return {
            "kind": "project_check",
            "checked_paths": checked,
            "missing_paths": missing,
            "checklist": checklist,
            "checked_at": now.isoformat(),
            "summary": summary,
        }

    async def _handle_periodic_summary(
        self,
        task: ProactiveTaskRecord,
        now: datetime,
    ) -> dict[str, Any]:
        window_hours = int(task.payload.get("window_hours", 24))
        since = now - timedelta(hours=window_hours)
        runs = await self._repository.list_runs(limit=200)
        recent = [r for r in runs if r.created_at >= since]
        succeeded = sum(1 for r in recent if r.status is ProactiveRunStatus.SUCCEEDED)
        failed = sum(1 for r in recent if r.status is ProactiveRunStatus.FAILED)
        summary = (
            f"Summary ({window_hours}h): {len(recent)} run(s) - "
            f"{succeeded} succeeded, {failed} failed."
        )
        await self._notifications.notify(
            kind=NotificationKind.SUMMARY,
            title=f"Periodic Summary: {task.title}",
            body=summary,
            severity=NotificationSeverity.INFO,
            task_id=task.task_id,
            metadata={"window_hours": window_hours, "succeeded": succeeded, "failed": failed},
            now=now,
        )
        return {
            "kind": "periodic_summary",
            "window_hours": window_hours,
            "total_runs": len(recent),
            "succeeded_runs": succeeded,
            "failed_runs": failed,
            "notification_sent": True,
            "summary": summary,
        }

    async def _handle_deadline_monitor(
        self,
        task: ProactiveTaskRecord,
        now: datetime,
    ) -> dict[str, Any]:
        deadlines = list(task.payload.get("deadlines") or [])
        warn_within_hours = float(task.payload.get("warn_within_hours", 24.0))
        flagged: list[dict[str, Any]] = []
        for item in deadlines:
            raw_due = item.get("due_at")
            if not isinstance(raw_due, str):
                continue
            try:
                due_dt = ensure_utc(datetime.fromisoformat(raw_due))
            except ValueError:
                logger.warning("Skipping deadline with invalid due_at: %r", raw_due)
                continue
            hours_left = (due_dt - now).total_seconds() / 3600.0
            if hours_left <= warn_within_hours:
                item_title = str(item.get("title") or "Deadline")
                overdue = hours_left < 0
                severity = (
                    NotificationSeverity.CRITICAL if overdue else NotificationSeverity.WARNING
                )
                flagged.append(
                    {
                        "title": item_title,
                        "due_at": due_dt.isoformat(),
                        "hours_remaining": round(hours_left, 2),
                        "overdue": overdue,
                    }
                )
                body = (
                    f"Deadline '{item_title}' is OVERDUE by {abs(hours_left):.1f}h."
                    if overdue
                    else f"Deadline '{item_title}' is due in {hours_left:.1f}h."
                )
                await self._notifications.notify(
                    kind=NotificationKind.DEADLINE_WARNING,
                    title=f"Deadline {'overdue' if overdue else 'approaching'}: {item_title}",
                    body=body,
                    severity=severity,
                    task_id=task.task_id,
                    metadata={"deadline": item, "hours_remaining": round(hours_left, 2)},
                    now=now,
                )
                await self.evaluate_rules(
                    AutomationTriggerKind.DEADLINE_APPROACHING,
                    {
                        "task_id": task.task_id,
                        "task_kind": task.task_kind.value,
                        "deadline_title": item_title,
                        "hours_remaining": hours_left,
                        "overdue": overdue,
                    },
                    now=now,
                )
        return {
            "kind": "deadline_monitor",
            "checked": len(deadlines),
            "flagged": flagged,
            "notification_sent": bool(flagged),
            "summary": (
                f"Checked {len(deadlines)} deadline(s); {len(flagged)} approaching or overdue."
            ),
        }

    async def _handle_scheduled_workflow(
        self,
        task: ProactiveTaskRecord,
        now: datetime,
    ) -> dict[str, Any]:
        workflow_id = str(task.payload.get("workflow_id") or "").strip()
        if not workflow_id:
            raise ProactiveValidationError(
                "scheduled_workflow task requires payload['workflow_id']."
            )
        parameters = dict(task.payload.get("parameters") or {})
        if self._workflow_trigger is None:
            raise ProactiveStateError(
                f"No workflow runner configured to execute workflow '{workflow_id}'."
            )
        result = await self._workflow_trigger(workflow_id, parameters, task.approved)
        return {
            "kind": "scheduled_workflow",
            "workflow_id": workflow_id,
            "workflow_result": result,
            "executed_at": now.isoformat(),
            "summary": f"Triggered workflow '{workflow_id}'.",
        }

    async def _handle_custom_rule_action(
        self,
        task: ProactiveTaskRecord,
        now: datetime,
    ) -> dict[str, Any]:
        triggered = await self.evaluate_rules(
            AutomationTriggerKind.SCHEDULE_TICK,
            {
                "task_id": task.task_id,
                "task_kind": task.task_kind.value,
                "priority": task.priority,
                "tags": tuple(task.payload.get("tags", ())),
            },
            now=now,
        )
        return {
            "kind": "custom_rule_action",
            "rules_triggered": [r.rule_id for r in triggered],
            "summary": f"Evaluated schedule rules; {len(triggered)} rule(s) triggered.",
        }
