"""SQLite persistence for Phase 15 proactive tasks, runs, rules, and notifications."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from aura.proactive.contracts import (
    AutomationActionKind,
    AutomationRuleRecord,
    AutomationTriggerKind,
    NotificationKind,
    NotificationSeverity,
    NotificationStatus,
    ProactiveNotificationRecord,
    ProactiveRetryPolicy,
    ProactiveRunRecord,
    ProactiveRunStatus,
    ProactiveTaskKind,
    ProactiveTaskRecord,
    ProactiveTaskStatus,
    ScheduleSpec,
)
from aura.proactive.exceptions import ProactiveNotFoundError
from aura.storage.database import DatabaseManager
from aura.tools.contracts import ToolRiskLevel


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _dump_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    normalized = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return normalized.isoformat()


def _row_to_task(row: Any) -> ProactiveTaskRecord:
    return ProactiveTaskRecord(
        task_id=row.id,
        title=row.title,
        description=row.description,
        task_kind=ProactiveTaskKind(row.task_kind),
        status=ProactiveTaskStatus(row.status),
        priority=int(row.priority),
        schedule=ScheduleSpec.model_validate_json(row.schedule_json),
        retry_policy=ProactiveRetryPolicy.model_validate_json(row.retry_policy_json),
        payload=json.loads(row.payload_json or "{}"),
        permission_scope=ToolRiskLevel(row.permission_scope),
        requires_approval=bool(row.requires_approval),
        approved=bool(row.approved),
        user_configured=bool(row.user_configured),
        notify_on_complete=bool(row.notify_on_complete),
        notify_on_failure=bool(row.notify_on_failure),
        next_run_at=_parse_dt(row.next_run_at),
        last_run_at=_parse_dt(row.last_run_at),
        run_count=int(row.run_count),
        consecutive_failures=int(row.consecutive_failures),
        last_error=row.last_error,
        created_at=_parse_dt(row.created_at) or datetime.now(UTC),
        updated_at=_parse_dt(row.updated_at) or datetime.now(UTC),
    )


def _row_to_run(row: Any) -> ProactiveRunRecord:
    return ProactiveRunRecord(
        run_id=row.id,
        task_id=row.task_id,
        attempt=int(row.attempt),
        status=ProactiveRunStatus(row.status),
        scheduled_for=_parse_dt(row.scheduled_for) or datetime.now(UTC),
        started_at=_parse_dt(row.started_at),
        completed_at=_parse_dt(row.completed_at),
        output=json.loads(row.output_json) if row.output_json else None,
        summary_text=row.summary_text or "",
        error=row.error,
        created_at=_parse_dt(row.created_at) or datetime.now(UTC),
    )


def _row_to_rule(row: Any) -> AutomationRuleRecord:
    return AutomationRuleRecord(
        rule_id=row.id,
        name=row.name,
        description=row.description or "",
        trigger_kind=AutomationTriggerKind(row.trigger_kind),
        enabled=bool(row.enabled),
        condition=json.loads(row.condition_json or "{}"),
        action_kind=AutomationActionKind(row.action_kind),
        action_config=json.loads(row.action_config_json or "{}"),
        cooldown_seconds=int(row.cooldown_seconds),
        last_triggered_at=_parse_dt(row.last_triggered_at),
        trigger_count=int(row.trigger_count),
        created_at=_parse_dt(row.created_at) or datetime.now(UTC),
        updated_at=_parse_dt(row.updated_at) or datetime.now(UTC),
    )


def _row_to_notification(row: Any) -> ProactiveNotificationRecord:
    return ProactiveNotificationRecord(
        notification_id=row.id,
        task_id=row.task_id,
        run_id=row.run_id,
        rule_id=row.rule_id,
        kind=NotificationKind(row.kind),
        severity=NotificationSeverity(row.severity),
        title=row.title,
        body=row.body,
        status=NotificationStatus(row.status),
        snoozed_until=_parse_dt(row.snoozed_until),
        metadata=json.loads(row.metadata_json or "{}"),
        created_at=_parse_dt(row.created_at) or datetime.now(UTC),
        updated_at=_parse_dt(row.updated_at) or datetime.now(UTC),
    )


class ProactiveRepository:
    """Transactional SQLite repository for Phase 15 proactive state."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def create_task(self, task: ProactiveTaskRecord) -> ProactiveTaskRecord:
        with self._db.session_scope() as session:
            session.execute(
                text(
                    "INSERT INTO proactive_tasks ("
                    "id, title, description, task_kind, status, priority, "
                    "schedule_json, retry_policy_json, payload_json, permission_scope, "
                    "requires_approval, approved, user_configured, notify_on_complete, "
                    "notify_on_failure, next_run_at, last_run_at, run_count, "
                    "consecutive_failures, last_error, created_at, updated_at"
                    ") VALUES ("
                    ":id, :title, :description, :task_kind, :status, :priority, "
                    ":schedule_json, :retry_policy_json, :payload_json, :permission_scope, "
                    ":requires_approval, :approved, :user_configured, :notify_on_complete, "
                    ":notify_on_failure, :next_run_at, :last_run_at, :run_count, "
                    ":consecutive_failures, :last_error, :created_at, :updated_at"
                    ")"
                ),
                {
                    "id": task.task_id,
                    "title": task.title,
                    "description": task.description,
                    "task_kind": task.task_kind.value,
                    "status": task.status.value,
                    "priority": task.priority,
                    "schedule_json": task.schedule.model_dump_json(),
                    "retry_policy_json": task.retry_policy.model_dump_json(),
                    "payload_json": json.dumps(task.payload, ensure_ascii=False),
                    "permission_scope": task.permission_scope.value,
                    "requires_approval": 1 if task.requires_approval else 0,
                    "approved": 1 if task.approved else 0,
                    "user_configured": 1 if task.user_configured else 0,
                    "notify_on_complete": 1 if task.notify_on_complete else 0,
                    "notify_on_failure": 1 if task.notify_on_failure else 0,
                    "next_run_at": _dump_dt(task.next_run_at),
                    "last_run_at": _dump_dt(task.last_run_at),
                    "run_count": task.run_count,
                    "consecutive_failures": task.consecutive_failures,
                    "last_error": task.last_error,
                    "created_at": _dump_dt(task.created_at),
                    "updated_at": _dump_dt(task.updated_at),
                },
            )
        return task

    async def get_task(self, task_id: str) -> ProactiveTaskRecord:
        with self._db.session_scope() as session:
            row = session.execute(
                text("SELECT * FROM proactive_tasks WHERE id = :id"),
                {"id": task_id},
            ).fetchone()
        if row is None:
            raise ProactiveNotFoundError(f"Scheduled task '{task_id}' was not found.")
        return _row_to_task(row)

    async def update_task(self, task: ProactiveTaskRecord) -> ProactiveTaskRecord:
        with self._db.session_scope() as session:
            res = session.execute(
                text(
                    "UPDATE proactive_tasks SET "
                    "title = :title, description = :description, status = :status, "
                    "priority = :priority, schedule_json = :schedule_json, "
                    "retry_policy_json = :retry_policy_json, payload_json = :payload_json, "
                    "permission_scope = :permission_scope, "
                    "requires_approval = :requires_approval, approved = :approved, "
                    "notify_on_complete = :notify_on_complete, "
                    "notify_on_failure = :notify_on_failure, "
                    "next_run_at = :next_run_at, last_run_at = :last_run_at, "
                    "run_count = :run_count, consecutive_failures = :consecutive_failures, "
                    "last_error = :last_error, updated_at = :updated_at "
                    "WHERE id = :id"
                ),
                {
                    "id": task.task_id,
                    "title": task.title,
                    "description": task.description,
                    "status": task.status.value,
                    "priority": task.priority,
                    "schedule_json": task.schedule.model_dump_json(),
                    "retry_policy_json": task.retry_policy.model_dump_json(),
                    "payload_json": json.dumps(task.payload, ensure_ascii=False),
                    "permission_scope": task.permission_scope.value,
                    "requires_approval": 1 if task.requires_approval else 0,
                    "approved": 1 if task.approved else 0,
                    "notify_on_complete": 1 if task.notify_on_complete else 0,
                    "notify_on_failure": 1 if task.notify_on_failure else 0,
                    "next_run_at": _dump_dt(task.next_run_at),
                    "last_run_at": _dump_dt(task.last_run_at),
                    "run_count": task.run_count,
                    "consecutive_failures": task.consecutive_failures,
                    "last_error": task.last_error,
                    "updated_at": _dump_dt(task.updated_at),
                },
            )
        if res.rowcount == 0:
            raise ProactiveNotFoundError(f"Scheduled task '{task.task_id}' was not found.")
        return task

    async def delete_task(self, task_id: str) -> None:
        with self._db.session_scope() as session:
            res = session.execute(
                text("DELETE FROM proactive_tasks WHERE id = :id"),
                {"id": task_id},
            )
        if res.rowcount == 0:
            raise ProactiveNotFoundError(f"Scheduled task '{task_id}' was not found.")

    async def list_tasks(
        self,
        *,
        status: ProactiveTaskStatus | None = None,
        task_kind: ProactiveTaskKind | None = None,
        limit: int = 100,
    ) -> tuple[ProactiveTaskRecord, ...]:
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit}
        if status is not None:
            clauses.append("status = :status")
            params["status"] = status.value
        if task_kind is not None:
            clauses.append("task_kind = :task_kind")
            params["task_kind"] = task_kind.value
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        query = (
            f"SELECT * FROM proactive_tasks {where} "
            "ORDER BY priority DESC, COALESCE(next_run_at, '9999') ASC, created_at ASC "
            "LIMIT :limit"
        )
        with self._db.session_scope() as session:
            rows = session.execute(text(query), params).fetchall()
        return tuple(_row_to_task(row) for row in rows)

    async def list_due_tasks(
        self,
        *,
        as_of: datetime,
        limit: int = 50,
    ) -> tuple[ProactiveTaskRecord, ...]:
        """Return scheduled tasks whose next_run_at <= as_of in priority order."""
        cutoff = _dump_dt(as_of)
        with self._db.session_scope() as session:
            rows = session.execute(
                text(
                    "SELECT * FROM proactive_tasks "
                    "WHERE status = 'scheduled' AND next_run_at IS NOT NULL "
                    "AND next_run_at <= :cutoff "
                    "ORDER BY priority DESC, next_run_at ASC LIMIT :limit"
                ),
                {"cutoff": cutoff, "limit": limit},
            ).fetchall()
        return tuple(_row_to_task(row) for row in rows)

    async def recover_interrupted_on_startup(self, *, now: datetime) -> int:
        """Mark stale RUNNING/QUEUED runs as INTERRUPTED and re-queue tasks safely."""
        now_iso = _dump_dt(now)
        with self._db.session_scope() as session:
            run_res = session.execute(
                text(
                    "UPDATE proactive_runs "
                    "SET status = 'interrupted', completed_at = :now, "
                    "error = COALESCE(error, 'Interrupted by application restart.') "
                    "WHERE status IN ('running', 'queued')"
                ),
                {"now": now_iso},
            )
            session.execute(
                text(
                    "UPDATE proactive_tasks "
                    "SET status = 'scheduled', updated_at = :now "
                    "WHERE status IN ('running', 'queued')"
                ),
                {"now": now_iso},
            )
        return int(run_res.rowcount or 0)

    async def create_run(self, run: ProactiveRunRecord) -> ProactiveRunRecord:
        with self._db.session_scope() as session:
            session.execute(
                text(
                    "INSERT INTO proactive_runs ("
                    "id, task_id, attempt, status, scheduled_for, started_at, "
                    "completed_at, output_json, summary_text, error, created_at"
                    ") VALUES ("
                    ":id, :task_id, :attempt, :status, :scheduled_for, :started_at, "
                    ":completed_at, :output_json, :summary_text, :error, :created_at"
                    ")"
                ),
                {
                    "id": run.run_id,
                    "task_id": run.task_id,
                    "attempt": run.attempt,
                    "status": run.status.value,
                    "scheduled_for": _dump_dt(run.scheduled_for),
                    "started_at": _dump_dt(run.started_at),
                    "completed_at": _dump_dt(run.completed_at),
                    "output_json": (
                        json.dumps(run.output, ensure_ascii=False)
                        if run.output is not None
                        else None
                    ),
                    "summary_text": run.summary_text,
                    "error": run.error,
                    "created_at": _dump_dt(run.created_at),
                },
            )
        return run

    async def update_run(self, run: ProactiveRunRecord) -> ProactiveRunRecord:
        with self._db.session_scope() as session:
            res = session.execute(
                text(
                    "UPDATE proactive_runs SET "
                    "status = :status, started_at = :started_at, completed_at = :completed_at, "
                    "output_json = :output_json, summary_text = :summary_text, error = :error "
                    "WHERE id = :id"
                ),
                {
                    "id": run.run_id,
                    "status": run.status.value,
                    "started_at": _dump_dt(run.started_at),
                    "completed_at": _dump_dt(run.completed_at),
                    "output_json": (
                        json.dumps(run.output, ensure_ascii=False)
                        if run.output is not None
                        else None
                    ),
                    "summary_text": run.summary_text,
                    "error": run.error,
                },
            )
        if res.rowcount == 0:
            raise ProactiveNotFoundError(f"Task run '{run.run_id}' was not found.")
        return run

    async def list_runs(
        self,
        *,
        task_id: str | None = None,
        limit: int = 50,
    ) -> tuple[ProactiveRunRecord, ...]:
        params: dict[str, Any] = {"limit": limit}
        where = ""
        if task_id is not None:
            where = "WHERE task_id = :task_id"
            params["task_id"] = task_id
        with self._db.session_scope() as session:
            rows = session.execute(
                text(
                    f"SELECT * FROM proactive_runs {where} "
                    "ORDER BY created_at DESC LIMIT :limit"
                ),
                params,
            ).fetchall()
        return tuple(_row_to_run(row) for row in rows)

    async def create_rule(self, rule: AutomationRuleRecord) -> AutomationRuleRecord:
        with self._db.session_scope() as session:
            session.execute(
                text(
                    "INSERT INTO proactive_rules ("
                    "id, name, description, trigger_kind, enabled, condition_json, "
                    "action_kind, action_config_json, cooldown_seconds, "
                    "last_triggered_at, trigger_count, created_at, updated_at"
                    ") VALUES ("
                    ":id, :name, :description, :trigger_kind, :enabled, :condition_json, "
                    ":action_kind, :action_config_json, :cooldown_seconds, "
                    ":last_triggered_at, :trigger_count, :created_at, :updated_at"
                    ")"
                ),
                {
                    "id": rule.rule_id,
                    "name": rule.name,
                    "description": rule.description,
                    "trigger_kind": rule.trigger_kind.value,
                    "enabled": 1 if rule.enabled else 0,
                    "condition_json": json.dumps(rule.condition, ensure_ascii=False),
                    "action_kind": rule.action_kind.value,
                    "action_config_json": json.dumps(rule.action_config, ensure_ascii=False),
                    "cooldown_seconds": rule.cooldown_seconds,
                    "last_triggered_at": _dump_dt(rule.last_triggered_at),
                    "trigger_count": rule.trigger_count,
                    "created_at": _dump_dt(rule.created_at),
                    "updated_at": _dump_dt(rule.updated_at),
                },
            )
        return rule

    async def get_rule(self, rule_id: str) -> AutomationRuleRecord:
        with self._db.session_scope() as session:
            row = session.execute(
                text("SELECT * FROM proactive_rules WHERE id = :id"),
                {"id": rule_id},
            ).fetchone()
        if row is None:
            raise ProactiveNotFoundError(f"Automation rule '{rule_id}' was not found.")
        return _row_to_rule(row)

    async def update_rule(self, rule: AutomationRuleRecord) -> AutomationRuleRecord:
        with self._db.session_scope() as session:
            res = session.execute(
                text(
                    "UPDATE proactive_rules SET "
                    "name = :name, description = :description, enabled = :enabled, "
                    "condition_json = :condition_json, action_kind = :action_kind, "
                    "action_config_json = :action_config_json, "
                    "cooldown_seconds = :cooldown_seconds, "
                    "last_triggered_at = :last_triggered_at, trigger_count = :trigger_count, "
                    "updated_at = :updated_at WHERE id = :id"
                ),
                {
                    "id": rule.rule_id,
                    "name": rule.name,
                    "description": rule.description,
                    "enabled": 1 if rule.enabled else 0,
                    "condition_json": json.dumps(rule.condition, ensure_ascii=False),
                    "action_kind": rule.action_kind.value,
                    "action_config_json": json.dumps(rule.action_config, ensure_ascii=False),
                    "cooldown_seconds": rule.cooldown_seconds,
                    "last_triggered_at": _dump_dt(rule.last_triggered_at),
                    "trigger_count": rule.trigger_count,
                    "updated_at": _dump_dt(rule.updated_at),
                },
            )
        if res.rowcount == 0:
            raise ProactiveNotFoundError(f"Automation rule '{rule.rule_id}' was not found.")
        return rule

    async def delete_rule(self, rule_id: str) -> None:
        with self._db.session_scope() as session:
            res = session.execute(
                text("DELETE FROM proactive_rules WHERE id = :id"),
                {"id": rule_id},
            )
        if res.rowcount == 0:
            raise ProactiveNotFoundError(f"Automation rule '{rule_id}' was not found.")

    async def list_rules(
        self,
        *,
        trigger_kind: AutomationTriggerKind | None = None,
        enabled_only: bool = False,
    ) -> tuple[AutomationRuleRecord, ...]:
        clauses: list[str] = []
        params: dict[str, Any] = {}
        if trigger_kind is not None:
            clauses.append("trigger_kind = :trigger_kind")
            params["trigger_kind"] = trigger_kind.value
        if enabled_only:
            clauses.append("enabled = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._db.session_scope() as session:
            rows = session.execute(
                text(f"SELECT * FROM proactive_rules {where} ORDER BY created_at ASC"),
                params,
            ).fetchall()
        return tuple(_row_to_rule(row) for row in rows)

    async def create_notification(
        self,
        notification: ProactiveNotificationRecord,
        *,
        max_retained: int = 500,
    ) -> ProactiveNotificationRecord:
        with self._db.session_scope() as session:
            session.execute(
                text(
                    "INSERT INTO proactive_notifications ("
                    "id, task_id, run_id, rule_id, kind, severity, title, body, "
                    "status, snoozed_until, metadata_json, created_at, updated_at"
                    ") VALUES ("
                    ":id, :task_id, :run_id, :rule_id, :kind, :severity, :title, :body, "
                    ":status, :snoozed_until, :metadata_json, :created_at, :updated_at"
                    ")"
                ),
                {
                    "id": notification.notification_id,
                    "task_id": notification.task_id,
                    "run_id": notification.run_id,
                    "rule_id": notification.rule_id,
                    "kind": notification.kind.value,
                    "severity": notification.severity.value,
                    "title": notification.title,
                    "body": notification.body,
                    "status": notification.status.value,
                    "snoozed_until": _dump_dt(notification.snoozed_until),
                    "metadata_json": json.dumps(notification.metadata, ensure_ascii=False),
                    "created_at": _dump_dt(notification.created_at),
                    "updated_at": _dump_dt(notification.updated_at),
                },
            )
            session.execute(
                text(
                    "DELETE FROM proactive_notifications WHERE id NOT IN ("
                    "SELECT id FROM proactive_notifications "
                    "ORDER BY created_at DESC LIMIT :keep)"
                ),
                {"keep": max_retained},
            )
        return notification

    async def get_notification(self, notification_id: str) -> ProactiveNotificationRecord:
        with self._db.session_scope() as session:
            row = session.execute(
                text("SELECT * FROM proactive_notifications WHERE id = :id"),
                {"id": notification_id},
            ).fetchone()
        if row is None:
            raise ProactiveNotFoundError(f"Notification '{notification_id}' was not found.")
        return _row_to_notification(row)

    async def update_notification(
        self,
        notification: ProactiveNotificationRecord,
    ) -> ProactiveNotificationRecord:
        with self._db.session_scope() as session:
            res = session.execute(
                text(
                    "UPDATE proactive_notifications SET "
                    "status = :status, snoozed_until = :snoozed_until, "
                    "metadata_json = :metadata_json, updated_at = :updated_at "
                    "WHERE id = :id"
                ),
                {
                    "id": notification.notification_id,
                    "status": notification.status.value,
                    "snoozed_until": _dump_dt(notification.snoozed_until),
                    "metadata_json": json.dumps(notification.metadata, ensure_ascii=False),
                    "updated_at": _dump_dt(notification.updated_at),
                },
            )
        if res.rowcount == 0:
            raise ProactiveNotFoundError(
                f"Notification '{notification.notification_id}' was not found."
            )
        return notification

    async def list_notifications(
        self,
        *,
        status: NotificationStatus | None = None,
        limit: int = 50,
    ) -> tuple[ProactiveNotificationRecord, ...]:
        params: dict[str, Any] = {"limit": limit}
        where = ""
        if status is not None:
            where = "WHERE status = :status"
            params["status"] = status.value
        with self._db.session_scope() as session:
            rows = session.execute(
                text(
                    f"SELECT * FROM proactive_notifications {where} "
                    "ORDER BY created_at DESC LIMIT :limit"
                ),
                params,
            ).fetchall()
        return tuple(_row_to_notification(row) for row in rows)

    async def wake_due_snoozed_notifications(self, *, as_of: datetime) -> int:
        cutoff = _dump_dt(as_of)
        with self._db.session_scope() as session:
            res = session.execute(
                text(
                    "UPDATE proactive_notifications "
                    "SET status = 'unread', snoozed_until = NULL, updated_at = :now "
                    "WHERE status = 'snoozed' AND snoozed_until IS NOT NULL "
                    "AND snoozed_until <= :now"
                ),
                {"now": cutoff},
            )
        return int(res.rowcount or 0)