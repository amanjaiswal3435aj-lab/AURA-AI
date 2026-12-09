"""Unit tests for Phase 15A Proactive Personal Assistant core engine."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text

from aura.core.event_bus import EventBus
from aura.proactive import (
    AutomationActionKind,
    AutomationTriggerKind,
    NotificationKind,
    NotificationSeverity,
    NotificationStatus,
    ProactiveConfig,
    ProactiveNotificationEvent,
    ProactivePermissionError,
    ProactiveRetryPolicy,
    ProactiveRunStatus,
    ProactiveService,
    ProactiveTaskKind,
    ProactiveTaskStatus,
    ProactiveTaskStatusEvent,
    ScheduleKind,
    ScheduleSpec,
    compute_next_run,
    resolve_local_wall_time,
)
from aura.storage.database import DatabaseConfig, DatabaseManager
from aura.tools.contracts import ToolRiskLevel


async def _make_db(tmp_path: Path) -> DatabaseManager:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "aura_p15.db"))
    await db.start()
    return db


def test_dst_spring_forward_gap_and_fall_back_fold() -> None:
    ny = ZoneInfo("America/New_York")

    # Spring-forward gap: 2026-03-08 02:30 does not exist (clocks jump 02:00 -> 03:00 EDT).
    spring_utc = resolve_local_wall_time(
        year=2026,
        month=3,
        day=8,
        hour=2,
        minute=30,
        tz=ny,
    )
    spring_local = spring_utc.astimezone(ny)
    assert (spring_local.year, spring_local.month, spring_local.day) == (2026, 3, 8)
    assert (spring_local.hour, spring_local.minute) == (3, 0)
    assert spring_local.utcoffset() == timedelta(hours=-4)

    # Fall-back overlap: 2026-11-01 01:30 happens twice -> picks fold=0 once.
    fall_utc = resolve_local_wall_time(
        year=2026,
        month=11,
        day=1,
        hour=1,
        minute=30,
        tz=ny,
    )
    fall_local = fall_utc.astimezone(ny)
    assert (fall_local.hour, fall_local.minute, fall_local.fold) == (1, 30, 0)

    # Next daily occurrence after fold=0 advances to Nov 2 (no duplicate on Nov 1 fold=1).
    daily_spec = ScheduleSpec(
        kind=ScheduleKind.DAILY,
        timezone="America/New_York",
        time_of_day="01:30",
    )
    next_utc = compute_next_run(daily_spec, after=fall_utc, run_count=1)
    assert next_utc is not None
    next_local = next_utc.astimezone(ny)
    assert (next_local.month, next_local.day, next_local.hour, next_local.minute) == (
        11,
        2,
        1,
        30,
    )


def test_monthly_schedule_clamps_day_of_month_for_february() -> None:
    spec = ScheduleSpec(
        kind=ScheduleKind.MONTHLY,
        timezone="UTC",
        time_of_day="09:00",
        day_of_month=31,
    )
    after = datetime(2026, 2, 1, 0, 0, tzinfo=UTC)
    nxt = compute_next_run(spec, after=after, run_count=0)
    assert nxt == datetime(2026, 2, 28, 9, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_one_time_and_recurring_reminders_survive_restart(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
    db1 = await _make_db(tmp_path)
    bus1 = EventBus()
    await bus1.start()
    seen_events: list[object] = []

    async def _on_notif(ev: ProactiveNotificationEvent) -> None:
        seen_events.append(ev)

    bus1.subscribe(ProactiveNotificationEvent, _on_notif)
    svc1 = ProactiveService(db1, ProactiveConfig(), event_bus=bus1, clock=lambda: t0)
    await svc1.start()

    once_task = await svc1.schedule_task(
        title="Submit lab report",
        task_kind=ProactiveTaskKind.ONE_TIME_REMINDER,
        schedule=ScheduleSpec(
            kind=ScheduleKind.ONCE,
            timezone="UTC",
            run_at=t0 + timedelta(minutes=10),
        ),
        payload={"message": "Upload PDF before noon."},
        now=t0,
    )
    rec_task = await svc1.schedule_task(
        title="Hydration break",
        task_kind=ProactiveTaskKind.RECURRING_REMINDER,
        schedule=ScheduleSpec(
            kind=ScheduleKind.INTERVAL,
            timezone="UTC",
            run_at=t0 + timedelta(minutes=10),
            interval_seconds=1800,
        ),
        payload={"message": "Drink a glass of water."},
        now=t0,
    )

    await svc1.stop()
    await bus1.stop()
    await db1.stop()

    t1 = t0 + timedelta(minutes=10)
    db2 = await _make_db(tmp_path)
    bus2 = EventBus()
    await bus2.start()
    bus2.subscribe(ProactiveNotificationEvent, _on_notif)
    svc2 = ProactiveService(db2, ProactiveConfig(), event_bus=bus2, clock=lambda: t1)
    await svc2.start()

    runs = await svc2.tick(now=t1)
    assert len(runs) == 2
    assert all(r.status is ProactiveRunStatus.SUCCEEDED for r in runs)

    once_after = await svc2.get_task(once_task.task_id)
    assert once_after.status is ProactiveTaskStatus.COMPLETED
    assert once_after.next_run_at is None
    assert once_after.run_count == 1

    rec_after = await svc2.get_task(rec_task.task_id)
    assert rec_after.status is ProactiveTaskStatus.SCHEDULED
    assert rec_after.run_count == 1
    assert rec_after.next_run_at == t1 + timedelta(seconds=1800)

    notifs = await svc2.notifications.list_notifications()
    assert len(notifs) == 2
    assert len(seen_events) == 2

    await svc2.stop()
    await bus2.stop()
    await db2.stop()


@pytest.mark.asyncio
async def test_startup_recovers_interrupted_running_tasks(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)
    db = await _make_db(tmp_path)
    svc1 = ProactiveService(db, ProactiveConfig(), clock=lambda: t0)
    await svc1.start()

    task = await svc1.schedule_task(
        title="Interrupted job",
        task_kind=ProactiveTaskKind.ONE_TIME_REMINDER,
        schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t0),
        now=t0,
    )
    # Simulate an abrupt crash leaving a task & run stuck in RUNNING state.
    with db.session_scope() as session:
        session.execute(
            text("UPDATE proactive_tasks SET status = 'running' WHERE id = :id"),
            {"id": task.task_id},
        )
        session.execute(
            text(
                "INSERT INTO proactive_runs "
                "(id, task_id, attempt, status, scheduled_for, started_at, created_at) "
                "VALUES ('prun_stuck', :tid, 1, 'running', :ts, :ts, :ts)"
            ),
            {"tid": task.task_id, "ts": t0.isoformat()},
        )

    await svc1.stop()

    svc2 = ProactiveService(db, ProactiveConfig(), clock=lambda: t0 + timedelta(minutes=1))
    await svc2.start()

    recovered_task = await svc2.get_task(task.task_id)
    assert recovered_task.status is ProactiveTaskStatus.SCHEDULED
    runs = await svc2.list_runs(task_id=task.task_id)
    assert runs[0].status is ProactiveRunStatus.INTERRUPTED

    await svc2.stop()
    await db.stop()


@pytest.mark.asyncio
async def test_pause_resume_and_hidden_task_rejection(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
    db = await _make_db(tmp_path)
    svc = ProactiveService(db, ProactiveConfig(), clock=lambda: t0)
    await svc.start()

    with pytest.raises(ProactivePermissionError):
        await svc.schedule_task(
            title="Secret background spy",
            task_kind=ProactiveTaskKind.PROJECT_CHECK,
            schedule=ScheduleSpec(kind=ScheduleKind.INTERVAL, interval_seconds=60),
            user_configured=False,
            now=t0,
        )

    task = await svc.schedule_task(
        title="Study DSA",
        task_kind=ProactiveTaskKind.STUDY_SCHEDULE,
        schedule=ScheduleSpec(
            kind=ScheduleKind.ONCE,
            run_at=t0 + timedelta(minutes=5),
        ),
        payload={"subject": "AVL Trees", "duration_minutes": 45},
        now=t0,
    )

    paused = await svc.pause_task(task.task_id, now=t0)
    assert paused.status is ProactiveTaskStatus.PAUSED
    assert await svc.tick(now=t0 + timedelta(minutes=6)) == ()

    resumed = await svc.resume_task(task.task_id, now=t0 + timedelta(minutes=6))
    assert resumed.status is ProactiveTaskStatus.SCHEDULED
    svc.pause_scheduler()
    assert await svc.tick(now=t0 + timedelta(minutes=7)) == ()

    svc.resume_scheduler()
    runs = await svc.tick(now=t0 + timedelta(minutes=7))
    assert len(runs) == 1
    assert runs[0].status is ProactiveRunStatus.SUCCEEDED
    assert "AVL Trees" in runs[0].summary_text

    snap = await svc.get_status_snapshot()
    assert snap.running is True
    assert snap.paused is False
    assert snap.unread_notification_count == 1

    await svc.stop()
    await db.stop()


@pytest.mark.asyncio
async def test_retry_backoff_and_failure_notification(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 10, 11, 0, tzinfo=UTC)
    db = await _make_db(tmp_path)
    svc = ProactiveService(db, ProactiveConfig(), clock=lambda: t0)
    await svc.start()

    attempts = 0

    async def _flaky_handler(task, now):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise RuntimeError(f"Transient failure #{attempts}")
        return {"summary": "Recovered on attempt 3"}

    svc.register_handler(ProactiveTaskKind.PROJECT_CHECK, _flaky_handler)

    task = await svc.schedule_task(
        title="Flaky check",
        task_kind=ProactiveTaskKind.PROJECT_CHECK,
        schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t0),
        retry_policy=ProactiveRetryPolicy(
            max_attempts=3,
            initial_delay_seconds=60.0,
            backoff_multiplier=2.0,
            max_delay_seconds=300.0,
        ),
        now=t0,
    )

    r1 = await svc.tick(now=t0)
    assert r1[0].status is ProactiveRunStatus.FAILED
    after_1 = await svc.get_task(task.task_id)
    assert after_1.status is ProactiveTaskStatus.SCHEDULED
    assert after_1.next_run_at == t0 + timedelta(seconds=60)

    t1 = t0 + timedelta(seconds=60)
    r2 = await svc.tick(now=t1)
    assert r2[0].status is ProactiveRunStatus.FAILED
    after_2 = await svc.get_task(task.task_id)
    assert after_2.next_run_at == t1 + timedelta(seconds=120)

    t2 = t1 + timedelta(seconds=120)
    r3 = await svc.tick(now=t2)
    assert r3[0].status is ProactiveRunStatus.SUCCEEDED
    after_3 = await svc.get_task(task.task_id)
    assert after_3.status is ProactiveTaskStatus.COMPLETED
    assert after_3.consecutive_failures == 0

    async def _always_fail(task, now):
        raise RuntimeError("Permanent outage")

    svc.register_handler(ProactiveTaskKind.CUSTOM_RULE_ACTION, _always_fail)
    perm_task = await svc.schedule_task(
        title="Doomed job",
        task_kind=ProactiveTaskKind.CUSTOM_RULE_ACTION,
        schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t2),
        retry_policy=ProactiveRetryPolicy(max_attempts=1, initial_delay_seconds=0.0),
        now=t2,
    )
    r_fail = await svc.tick(now=t2)
    assert r_fail[0].status is ProactiveRunStatus.FAILED
    perm_after = await svc.get_task(perm_task.task_id)
    assert perm_after.status is ProactiveTaskStatus.FAILED
    notifs = await svc.notifications.list_notifications()
    assert any(
        n.kind is NotificationKind.FAILURE and n.task_id == perm_task.task_id
        for n in notifs
    )

    await svc.stop()
    await db.stop()


@pytest.mark.asyncio
async def test_permission_gate_approval_and_workflow_execution(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    db = await _make_db(tmp_path)
    wf_calls: list[tuple[str, dict, bool]] = []

    async def _fake_wf(wf_id: str, params: dict, approved: bool) -> dict:
        wf_calls.append((wf_id, params, approved))
        return {"status": "completed", "workflow_id": wf_id}

    svc = ProactiveService(
        db,
        ProactiveConfig(),
        approved_directories=(tmp_path,),
        workflow_trigger=_fake_wf,
        clock=lambda: t0,
    )
    await svc.start()

    wf_task = await svc.schedule_task(
        title="Nightly backup workflow",
        task_kind=ProactiveTaskKind.SCHEDULED_WORKFLOW,
        schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t0),
        payload={"workflow_id": "wf_nightly_backup", "parameters": {"target": "docs"}},
        permission_scope=ToolRiskLevel.LOCAL_WRITE,
        now=t0,
    )
    assert wf_task.requires_approval is True

    runs_blocked = await svc.tick(now=t0)
    assert runs_blocked[0].status is ProactiveRunStatus.AWAITING_APPROVAL
    assert wf_calls == []
    blocked_task = await svc.get_task(wf_task.task_id)
    assert blocked_task.status is ProactiveTaskStatus.AWAITING_APPROVAL

    notifs = await svc.notifications.list_notifications()
    assert any(n.kind is NotificationKind.APPROVAL_REQUIRED for n in notifs)

    await svc.approve_task(wf_task.task_id, now=t0 + timedelta(minutes=1))
    runs_ok = await svc.tick(now=t0 + timedelta(minutes=1))
    assert runs_ok[0].status is ProactiveRunStatus.SUCCEEDED
    assert wf_calls == [("wf_nightly_backup", {"target": "docs"}, True)]

    bad_proj = await svc.schedule_task(
        title="Unapproved path check",
        task_kind=ProactiveTaskKind.PROJECT_CHECK,
        schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t0 + timedelta(minutes=2)),
        payload={"paths": [str(tmp_path.parent / "outside_secret_dir")]},
        now=t0 + timedelta(minutes=2),
    )
    r_bad = await svc.tick(now=t0 + timedelta(minutes=2))
    assert r_bad[0].status is ProactiveRunStatus.FAILED
    assert "outside approved directories" in (r_bad[0].error or "")
    assert (await svc.get_task(bad_proj.task_id)).status is ProactiveTaskStatus.FAILED

    await svc.stop()
    await db.stop()


@pytest.mark.asyncio
async def test_cancel_running_task_cleanly(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)
    db = await _make_db(tmp_path)
    svc = ProactiveService(db, ProactiveConfig(), clock=lambda: t0)
    await svc.start()

    started_evt = asyncio.Event()

    async def _slow_handler(task, now):
        started_evt.set()
        await asyncio.sleep(30.0)
        return {"summary": "Should not complete"}

    svc.register_handler(ProactiveTaskKind.DAILY_PLAN, _slow_handler)
    task = await svc.schedule_task(
        title="Slow plan",
        task_kind=ProactiveTaskKind.DAILY_PLAN,
        schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t0),
        now=t0,
    )

    tick_task = asyncio.create_task(svc.tick(now=t0))
    await asyncio.wait_for(started_evt.wait(), timeout=2.0)

    cancelled = await svc.cancel_task(task.task_id, now=t0 + timedelta(seconds=1))
    await tick_task

    assert cancelled.status is ProactiveTaskStatus.CANCELLED
    assert cancelled.next_run_at is None
    runs = await svc.list_runs(task_id=task.task_id)
    assert runs[0].status is ProactiveRunStatus.CANCELLED

    await svc.stop()
    await db.stop()


@pytest.mark.asyncio
async def test_deadline_monitor_calendar_alerts_rules_and_quiet_hours(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 10, 23, 0, tzinfo=UTC)
    db = await _make_db(tmp_path)
    bus = EventBus()
    await bus.start()
    status_events: list[ProactiveTaskStatusEvent] = []

    async def _on_status(ev: ProactiveTaskStatusEvent) -> None:
        status_events.append(ev)

    bus.subscribe(ProactiveTaskStatusEvent, _on_status)

    cfg = ProactiveConfig(
        default_timezone="UTC",
        quiet_hours_start="22:00",
        quiet_hours_end="07:00",
    )
    svc = ProactiveService(db, cfg, event_bus=bus, clock=lambda: t0)
    await svc.start()

    rule = await svc.create_rule(
        name="Escalate urgent deadline",
        trigger_kind=AutomationTriggerKind.DEADLINE_APPROACHING,
        action_kind=AutomationActionKind.NOTIFY,
        condition={"within_hours": 12.0},
        action_config={
            "title": "Urgent deadline alert",
            "body": "Less than 12 hours remaining!",
            "severity": NotificationSeverity.CRITICAL.value,
        },
        cooldown_seconds=3600,
        now=t0,
    )

    await svc.schedule_task(
        title="Monitor semester deadlines",
        task_kind=ProactiveTaskKind.DEADLINE_MONITOR,
        schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t0),
        payload={
            "warn_within_hours": 24.0,
            "deadlines": [
                {"title": "PDE Assignment", "due_at": (t0 + timedelta(hours=6)).isoformat()},
                {"title": "Far future exam", "due_at": (t0 + timedelta(days=10)).isoformat()},
            ],
        },
        now=t0,
    )
    await svc.schedule_task(
        title="Calendar alert check",
        task_kind=ProactiveTaskKind.CALENDAR_NOTIFICATION,
        schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t0),
        payload={
            "lead_minutes": 20,
            "events": [
                {"title": "Team Sync", "start_at": (t0 + timedelta(minutes=10)).isoformat()},
            ],
        },
        now=t0,
    )
    await svc.schedule_task(
        title="Daily summary",
        task_kind=ProactiveTaskKind.PERIODIC_SUMMARY,
        schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=t0),
        payload={"window_hours": 24},
        now=t0,
    )

    runs = await svc.tick(now=t0)
    assert len(runs) == 3
    assert all(r.status is ProactiveRunStatus.SUCCEEDED for r in runs)

    rules_after = await svc.list_rules()
    assert rules_after[0].rule_id == rule.rule_id
    assert rules_after[0].trigger_count == 1
    second_eval = await svc.evaluate_rules(
        AutomationTriggerKind.DEADLINE_APPROACHING,
        {"hours_remaining": 4.0},
        now=t0 + timedelta(minutes=5),
    )
    assert second_eval == ()

    notifs = await svc.notifications.list_notifications()
    kinds = {n.kind for n in notifs}
    assert NotificationKind.DEADLINE_WARNING in kinds
    assert NotificationKind.RULE_TRIGGERED in kinds
    assert NotificationKind.CALENDAR_ALERT in kinds
    assert NotificationKind.SUMMARY in kinds

    crit_notifs = [n for n in notifs if n.severity is NotificationSeverity.CRITICAL]
    info_notifs = [n for n in notifs if n.severity is NotificationSeverity.INFO]
    assert crit_notifs and not crit_notifs[0].metadata.get("quiet_deferred")
    assert info_notifs and info_notifs[0].metadata.get("quiet_deferred") is True

    target_n = info_notifs[0]
    snoozed = await svc.notifications.snooze(target_n.notification_id, minutes=10, now=t0)
    assert snoozed.status is NotificationStatus.SNOOZED
    await svc.tick(now=t0 + timedelta(minutes=11))
    woken = await svc.repository.get_notification(target_n.notification_id)
    assert woken.status is NotificationStatus.UNREAD

    acked = await svc.notifications.mark_status(
        target_n.notification_id,
        NotificationStatus.ACKNOWLEDGED,
        now=t0 + timedelta(minutes=12),
    )
    assert acked.status is NotificationStatus.ACKNOWLEDGED
    assert len(status_events) >= 3

    await svc.stop()
    await bus.stop()
    await db.stop()