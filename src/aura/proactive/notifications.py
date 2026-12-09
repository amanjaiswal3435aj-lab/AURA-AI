"""User-visible notification engine with persistence, quiet hours, and snooze."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from aura.core.event_bus import EventBus, EventBusState
from aura.proactive.contracts import (
    NotificationKind,
    NotificationSeverity,
    NotificationStatus,
    ProactiveConfig,
    ProactiveNotificationEvent,
    ProactiveNotificationRecord,
)
from aura.proactive.exceptions import ProactiveValidationError
from aura.proactive.repository import ProactiveRepository
from aura.proactive.schedule import ensure_utc, get_zoneinfo, parse_hhmm


class NotificationEngine:
    """Persist, publish, snooze, and manage user-visible proactive notifications."""

    def __init__(
        self,
        repository: ProactiveRepository,
        config: ProactiveConfig,
        *,
        event_bus: EventBus | None = None,
    ) -> None:
        self._repository = repository
        self._config = config
        self._event_bus = event_bus

    def is_in_quiet_hours(self, now: datetime) -> bool:
        """Return whether the local clock falls inside configured quiet hours."""
        start_s = self._config.quiet_hours_start
        end_s = self._config.quiet_hours_end
        if not start_s or not end_s:
            return False
        tz = get_zoneinfo(self._config.default_timezone)
        local_now = ensure_utc(now).astimezone(tz)
        now_mins = local_now.hour * 60 + local_now.minute
        sh, sm = parse_hhmm(start_s)
        eh, em = parse_hhmm(end_s)
        start_mins = sh * 60 + sm
        end_mins = eh * 60 + em
        if start_mins == end_mins:
            return False
        if start_mins < end_mins:
            return start_mins <= now_mins < end_mins
        return now_mins >= start_mins or now_mins < end_mins

    async def notify(
        self,
        *,
        kind: NotificationKind,
        title: str,
        body: str,
        severity: NotificationSeverity = NotificationSeverity.INFO,
        task_id: str | None = None,
        run_id: str | None = None,
        rule_id: str | None = None,
        metadata: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> ProactiveNotificationRecord:
        """Persist a notification and publish it on the EventBus if active."""
        ts = ensure_utc(now) if now is not None else datetime.now(UTC)
        quiet_deferred = (
            self.is_in_quiet_hours(ts) and severity is not NotificationSeverity.CRITICAL
        )
        merged_meta = dict(metadata or {})
        if quiet_deferred:
            merged_meta["quiet_deferred"] = True

        record = ProactiveNotificationRecord(
            notification_id=f"ntf_{uuid4().hex[:16]}",
            task_id=task_id,
            run_id=run_id,
            rule_id=rule_id,
            kind=kind,
            severity=severity,
            title=title[:200],
            body=body[:4000],
            status=NotificationStatus.UNREAD,
            metadata=merged_meta,
            created_at=ts,
            updated_at=ts,
        )
        await self._repository.create_notification(
            record,
            max_retained=self._config.max_notifications_retained,
        )

        if self._event_bus is not None and self._event_bus.state is EventBusState.RUNNING:
            await self._event_bus.publish(
                ProactiveNotificationEvent(
                    notification_id=record.notification_id,
                    kind=record.kind.value,
                    severity=record.severity.value,
                    title=record.title,
                    body=record.body,
                    task_id=record.task_id,
                    quiet_deferred=quiet_deferred,
                )
            )

        return record

    async def mark_status(
        self,
        notification_id: str,
        status: NotificationStatus,
        *,
        now: datetime | None = None,
    ) -> ProactiveNotificationRecord:
        """Transition a notification to READ, ACKNOWLEDGED, or DISMISSED."""
        ts = ensure_utc(now) if now is not None else datetime.now(UTC)
        existing = await self._repository.get_notification(notification_id)
        updated = existing.model_copy(
            update={
                "status": status,
                "snoozed_until": (
                    existing.snoozed_until
                    if status is NotificationStatus.SNOOZED
                    else None
                ),
                "updated_at": ts,
            }
        )
        return await self._repository.update_notification(updated)

    async def snooze(
        self,
        notification_id: str,
        *,
        minutes: int,
        now: datetime | None = None,
    ) -> ProactiveNotificationRecord:
        """Snooze a notification for a bounded number of minutes."""
        if minutes < 1 or minutes > 10_080:
            raise ProactiveValidationError("Snooze duration must be between 1 and 10080 minutes.")
        ts = ensure_utc(now) if now is not None else datetime.now(UTC)
        existing = await self._repository.get_notification(notification_id)
        updated = existing.model_copy(
            update={
                "status": NotificationStatus.SNOOZED,
                "snoozed_until": ts + timedelta(minutes=minutes),
                "updated_at": ts,
            }
        )
        return await self._repository.update_notification(updated)

    async def wake_due_snoozed(self, *, now: datetime | None = None) -> int:
        """Return snoozed notifications whose snooze window elapsed back to UNREAD."""
        ts = ensure_utc(now) if now is not None else datetime.now(UTC)
        return await self._repository.wake_due_snoozed_notifications(as_of=ts)

    async def list_notifications(
        self,
        *,
        status: NotificationStatus | None = None,
        limit: int = 50,
    ) -> tuple[ProactiveNotificationRecord, ...]:
        """List persisted notifications ordered newest-first."""
        return await self._repository.list_notifications(status=status, limit=limit)