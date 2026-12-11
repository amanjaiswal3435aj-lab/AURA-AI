"""Immutable contracts and EventBus events for Phase 15 proactive assistant."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from aura.core.events import Event
from aura.tools.contracts import ToolRiskLevel

_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class ProactiveTaskKind(StrEnum):
    """Supported user-configured proactive task categories."""

    ONE_TIME_REMINDER = "one_time_reminder"
    RECURRING_REMINDER = "recurring_reminder"
    DAILY_PLAN = "daily_plan"
    CALENDAR_NOTIFICATION = "calendar_notification"
    STUDY_SCHEDULE = "study_schedule"
    PROJECT_CHECK = "project_check"
    PERIODIC_SUMMARY = "periodic_summary"
    DEADLINE_MONITOR = "deadline_monitor"
    SCHEDULED_WORKFLOW = "scheduled_workflow"
    CUSTOM_RULE_ACTION = "custom_rule_action"


class ProactiveTaskStatus(StrEnum):
    """Explicit visible lifecycle state of a scheduled proactive task."""

    SCHEDULED = "scheduled"
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ProactiveRunStatus(StrEnum):
    """Execution outcome of a single scheduled task run attempt."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    AWAITING_APPROVAL = "awaiting_approval"
    INTERRUPTED = "interrupted"


class ScheduleKind(StrEnum):
    """Supported deterministic schedule cadences."""

    ONCE = "once"
    INTERVAL = "interval"
    DAILY = "daily"
    WEEKLY = "weekly"
    MONTHLY = "monthly"


class AutomationTriggerKind(StrEnum):
    """Events that can evaluate user-configured automation rules."""

    DEADLINE_APPROACHING = "deadline_approaching"
    CALENDAR_EVENT_SOON = "calendar_event_soon"
    TASK_COMPLETED = "task_completed"
    TASK_FAILED = "task_failed"
    SCHEDULE_TICK = "schedule_tick"
    MANUAL = "manual"


class AutomationActionKind(StrEnum):
    """Actions a user-configured automation rule may take."""

    NOTIFY = "notify"
    TRIGGER_TASK = "trigger_task"
    TRIGGER_WORKFLOW = "trigger_workflow"


class NotificationKind(StrEnum):
    """Categories of user-visible proactive notifications."""

    REMINDER = "reminder"
    COMPLETION = "completion"
    FAILURE = "failure"
    DEADLINE_WARNING = "deadline_warning"
    CALENDAR_ALERT = "calendar_alert"
    APPROVAL_REQUIRED = "approval_required"
    SUMMARY = "summary"
    RULE_TRIGGERED = "rule_triggered"


class NotificationSeverity(StrEnum):
    """Urgency level of a proactive notification."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class NotificationStatus(StrEnum):
    """User interaction state for a persisted notification."""

    UNREAD = "unread"
    READ = "read"
    ACKNOWLEDGED = "acknowledged"
    DISMISSED = "dismissed"
    SNOOZED = "snoozed"


class _StrictModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)


class ProactiveRetryPolicy(_StrictModel):
    """Bounded exponential-backoff retry policy for transient task failures."""

    max_attempts: int = Field(default=3, ge=1, le=10)
    initial_delay_seconds: float = Field(default=30.0, ge=0.0, le=86400.0)
    backoff_multiplier: float = Field(default=2.0, ge=1.0, le=10.0)
    max_delay_seconds: float = Field(default=3600.0, ge=0.0, le=604800.0)
    retry_on_timeout: bool = True

    @model_validator(mode="after")
    def validate_delays(self) -> ProactiveRetryPolicy:
        if self.max_delay_seconds < self.initial_delay_seconds:
            raise ValueError("max_delay_seconds must be >= initial_delay_seconds.")
        return self

    def delay_for_retry(self, failed_attempt: int) -> float:
        """Compute bounded backoff delay in seconds after a failed 1-indexed attempt."""
        if failed_attempt < 1:
            raise ValueError("failed_attempt must be >= 1.")
        raw = self.initial_delay_seconds * (self.backoff_multiplier ** (failed_attempt - 1))
        return min(self.max_delay_seconds, raw)


class ScheduleSpec(_StrictModel):
    """Timezone-aware, DST-safe schedule definition."""

    kind: ScheduleKind
    timezone: str = Field(default="UTC", min_length=1, max_length=64)
    run_at: datetime | None = None
    interval_seconds: int | None = Field(default=None, ge=10, le=31_536_000)
    time_of_day: str | None = None
    weekdays: tuple[int, ...] = ()
    day_of_month: int | None = Field(default=None, ge=1, le=31)
    end_at: datetime | None = None
    max_runs: int | None = Field(default=None, ge=1, le=100_000)

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        cleaned = value.strip()
        try:
            ZoneInfo(cleaned)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown IANA timezone: '{cleaned}'.") from exc
        return cleaned

    @field_validator("time_of_day")
    @classmethod
    def validate_time_of_day(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not _HHMM_RE.match(cleaned):
            raise ValueError("time_of_day must use 24-hour 'HH:MM' format.")
        return cleaned

    @field_validator("weekdays")
    @classmethod
    def validate_weekdays(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        for day in value:
            if day < 0 or day > 6:
                raise ValueError("weekdays entries must be integers 0 (Mon) through 6 (Sun).")
        return tuple(sorted(set(value)))

    @model_validator(mode="after")
    def validate_schedule_fields(self) -> ScheduleSpec:
        if self.run_at is not None and self.run_at.tzinfo is None:
            raise ValueError("run_at must be timezone-aware.")
        if self.end_at is not None and self.end_at.tzinfo is None:
            raise ValueError("end_at must be timezone-aware.")

        if self.kind is ScheduleKind.ONCE:
            if self.run_at is None:
                raise ValueError("ScheduleKind.ONCE requires run_at.")
        elif self.kind is ScheduleKind.INTERVAL:
            if self.interval_seconds is None:
                raise ValueError("ScheduleKind.INTERVAL requires interval_seconds.")
        elif self.kind is ScheduleKind.DAILY:
            if self.time_of_day is None:
                raise ValueError("ScheduleKind.DAILY requires time_of_day ('HH:MM').")
        elif self.kind is ScheduleKind.WEEKLY:
            if self.time_of_day is None or not self.weekdays:
                raise ValueError("ScheduleKind.WEEKLY requires time_of_day and weekdays.")
        elif self.kind is ScheduleKind.MONTHLY:
            if self.time_of_day is None or self.day_of_month is None:
                raise ValueError("ScheduleKind.MONTHLY requires time_of_day and day_of_month.")
        return self


class ProactiveTaskRecord(_StrictModel):
    """Persisted record of a user-configured scheduled task."""

    task_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    task_kind: ProactiveTaskKind
    status: ProactiveTaskStatus = ProactiveTaskStatus.SCHEDULED
    priority: int = Field(default=50, ge=1, le=100)
    schedule: ScheduleSpec
    retry_policy: ProactiveRetryPolicy = Field(default_factory=ProactiveRetryPolicy)
    payload: dict[str, Any] = Field(default_factory=dict)
    permission_scope: ToolRiskLevel = ToolRiskLevel.READ_ONLY
    requires_approval: bool = False
    approved: bool = False
    user_configured: bool = True
    notify_on_complete: bool = True
    notify_on_failure: bool = True
    next_run_at: datetime | None = None
    last_run_at: datetime | None = None
    run_count: int = Field(default=0, ge=0)
    consecutive_failures: int = Field(default=0, ge=0)
    last_error: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ProactiveRunRecord(_StrictModel):
    """Persisted record of one execution attempt for a scheduled task."""

    run_id: str = Field(min_length=1, max_length=64)
    task_id: str = Field(min_length=1, max_length=64)
    attempt: int = Field(default=1, ge=1)
    status: ProactiveRunStatus
    scheduled_for: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None
    output: dict[str, Any] | None = None
    summary_text: str = ""
    error: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class AutomationRuleRecord(_StrictModel):
    """Persisted user-configured automation rule."""

    rule_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    trigger_kind: AutomationTriggerKind
    enabled: bool = True
    condition: dict[str, Any] = Field(default_factory=dict)
    action_kind: AutomationActionKind
    action_config: dict[str, Any] = Field(default_factory=dict)
    cooldown_seconds: int = Field(default=0, ge=0, le=604_800)
    last_triggered_at: datetime | None = None
    trigger_count: int = Field(default=0, ge=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ProactiveNotificationRecord(_StrictModel):
    """Persisted user-visible notification record."""

    notification_id: str = Field(min_length=1, max_length=64)
    task_id: str | None = None
    run_id: str | None = None
    rule_id: str | None = None
    kind: NotificationKind
    severity: NotificationSeverity = NotificationSeverity.INFO
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=4000)
    status: NotificationStatus = NotificationStatus.UNREAD
    snoozed_until: datetime | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ProactiveConfig(_StrictModel):
    """Validated runtime configuration for Phase 15 proactive assistant."""

    enabled: bool = True
    start_background_loop: bool = False
    poll_interval_seconds: float = Field(default=1.0, ge=0.05, le=3600.0)
    max_concurrent_runs: int = Field(default=3, ge=1, le=20)
    default_timezone: str = Field(default="UTC", min_length=1, max_length=64)
    default_retry_policy: ProactiveRetryPolicy = Field(default_factory=ProactiveRetryPolicy)
    max_notifications_retained: int = Field(default=500, ge=10, le=10_000)
    require_explicit_user_configuration: bool = True
    require_approval_for_write_scopes: bool = True
    quiet_hours_start: str | None = None
    quiet_hours_end: str | None = None

    @field_validator("default_timezone")
    @classmethod
    def validate_default_tz(cls, value: str) -> str:
        cleaned = value.strip()
        try:
            ZoneInfo(cleaned)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown default IANA timezone: '{cleaned}'.") from exc
        return cleaned

    @field_validator("quiet_hours_start", "quiet_hours_end")
    @classmethod
    def validate_quiet_hhmm(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not _HHMM_RE.match(cleaned):
            raise ValueError("Quiet hour boundaries must use 24-hour 'HH:MM' format.")
        return cleaned


class SchedulerStatusSnapshot(_StrictModel):
    """Visible operational status of the proactive scheduler and queue."""

    running: bool
    paused: bool
    background_loop_active: bool
    active_task_ids: tuple[str, ...] = ()
    scheduled_count: int = Field(default=0, ge=0)
    queued_count: int = Field(default=0, ge=0)
    paused_count: int = Field(default=0, ge=0)
    awaiting_approval_count: int = Field(default=0, ge=0)
    unread_notification_count: int = Field(default=0, ge=0)
    last_tick_at: datetime | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ProactiveTaskStatusEvent(Event):
    """EventBus notification emitted when a proactive task changes status."""

    task_id: str
    title: str
    task_kind: str
    status: str
    run_id: str | None = None
    summary: str = ""
    error: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ProactiveNotificationEvent(Event):
    """EventBus notification emitted when a user-visible notification is created."""

    notification_id: str
    kind: str
    severity: str
    title: str
    body: str
    task_id: str | None = None
    quiet_deferred: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ProactiveRuleTriggeredEvent(Event):
    """EventBus notification emitted when an automation rule fires."""

    rule_id: str
    rule_name: str
    trigger_kind: str
    action_kind: str
    details: dict[str, Any] = field(default_factory=dict)
