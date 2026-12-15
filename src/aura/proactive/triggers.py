"""Event-driven trigger matchers for schedule/cron, filesystem drops, and hotkeys."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any


class EventTriggerKind(StrEnum):
    """Supported event-driven trigger categories in Section 7."""

    SCHEDULE_CRON = "schedule_cron"
    FILESYSTEM_EVENT = "filesystem_event"
    CLIPBOARD_HOTKEY = "clipboard_hotkey"


@dataclass(frozen=True)
class EventTriggerSpec:
    """Declarative rule for an event-driven trigger."""

    trigger_id: str
    kind: EventTriggerKind
    cron: str | None = None
    watch_dir: str | None = None
    extensions: tuple[str, ...] = ()
    hotkey: str | None = None
    mode: str | None = None
    workflow_id: str | None = None
    enabled: bool = True


@dataclass(frozen=True)
class TriggerMatchResult:
    """Result of evaluating an EventTriggerSpec against an incoming event."""

    matched: bool
    trigger_id: str
    kind: EventTriggerKind
    workflow_id: str | None
    payload: dict[str, Any]


def _parse_cron_field(token: str, min_val: int, max_val: int) -> set[int]:
    part = token.strip()
    if part == "*":
        return set(range(min_val, max_val + 1))

    values: set[int] = set()
    for chunk in part.split(","):
        item = chunk.strip()
        step = 1
        if "/" in item:
            base, step_s = item.split("/", 1)
            step = int(step_s)
            if step <= 0:
                raise ValueError(f"Cron step must be positive: '{token}'")
        else:
            base = item

        if base == "*":
            start, end = min_val, max_val
        elif "-" in base:
            s_raw, e_raw = base.split("-", 1)
            start, end = int(s_raw), int(e_raw)
        else:
            start = end = int(base)

        if start < min_val or end > max_val or start > end:
            raise ValueError(f"Cron field out of range [{min_val}..{max_val}]: '{token}'")
        values.update(range(start, end + 1, step))
    return values


def matches_cron(cron_expr: str, at_time: datetime) -> bool:
    """Return True when a 5-field cron expression matches at_time."""
    parts = cron_expr.strip().split()
    if len(parts) != 5:
        raise ValueError(f"Expected 5-field cron expression, got '{cron_expr}'.")

    minutes = _parse_cron_field(parts[0], 0, 59)
    hours = _parse_cron_field(parts[1], 0, 23)
    days_of_month = _parse_cron_field(parts[2], 1, 31)
    months = _parse_cron_field(parts[3], 1, 12)
    # Support 0-6 (Sun=0..Sat=6) and normalize 7 -> 0
    raw_dow = _parse_cron_field(parts[4], 0, 7)
    days_of_week = {0 if d == 7 else d for d in raw_dow}

    # Python weekday(): Mon=0..Sun=6 -> cron Sun=0..Sat=6
    cron_dow = (at_time.weekday() + 1) % 7

    return (
        at_time.minute in minutes
        and at_time.hour in hours
        and at_time.day in days_of_month
        and at_time.month in months
        and cron_dow in days_of_week
    )


def evaluate_event_trigger(
    spec: EventTriggerSpec,
    event: dict[str, Any],
) -> TriggerMatchResult:
    """Evaluate one EventTriggerSpec against a normalized event dictionary."""
    if not spec.enabled:
        return TriggerMatchResult(
            matched=False,
            trigger_id=spec.trigger_id,
            kind=spec.kind,
            workflow_id=spec.workflow_id,
            payload={},
        )

    if spec.kind == EventTriggerKind.SCHEDULE_CRON:
        at_raw = event.get("timestamp")
        if not isinstance(at_raw, datetime) or not spec.cron:
            return TriggerMatchResult(False, spec.trigger_id, spec.kind, spec.workflow_id, {})
        if matches_cron(spec.cron, at_raw):
            slot_key = at_raw.strftime("%Y-%m-%dT%H:%M")
            return TriggerMatchResult(
                matched=True,
                trigger_id=spec.trigger_id,
                kind=spec.kind,
                workflow_id=spec.workflow_id,
                payload={"slot": slot_key, "cron": spec.cron},
            )
        return TriggerMatchResult(False, spec.trigger_id, spec.kind, spec.workflow_id, {})

    if spec.kind == EventTriggerKind.FILESYSTEM_EVENT:
        raw_file = event.get("file_path")
        if not raw_file or not spec.watch_dir:
            return TriggerMatchResult(False, spec.trigger_id, spec.kind, spec.workflow_id, {})
        watched_root = Path(spec.watch_dir).expanduser().resolve()
        candidate = Path(str(raw_file)).expanduser().resolve()
        try:
            candidate.relative_to(watched_root)
        except ValueError:
            return TriggerMatchResult(False, spec.trigger_id, spec.kind, spec.workflow_id, {})

        if spec.extensions:
            allowed_exts = {
                e.lower() if e.startswith(".") else f".{e.lower()}" for e in spec.extensions
            }
            if candidate.suffix.lower() not in allowed_exts:
                return TriggerMatchResult(False, spec.trigger_id, spec.kind, spec.workflow_id, {})

        return TriggerMatchResult(
            matched=True,
            trigger_id=spec.trigger_id,
            kind=spec.kind,
            workflow_id=spec.workflow_id,
            payload={
                "file_path": str(candidate),
                "watch_dir": str(watched_root),
                "event_type": str(event.get("event_type") or "created"),
            },
        )

    if spec.kind == EventTriggerKind.CLIPBOARD_HOTKEY:
        text = str(event.get("text") or "").strip()
        if not text:
            return TriggerMatchResult(False, spec.trigger_id, spec.kind, spec.workflow_id, {})
        ev_hotkey = event.get("hotkey")
        if (
            spec.hotkey
            and ev_hotkey
            and str(ev_hotkey).strip().lower() != spec.hotkey.strip().lower()
        ):
            return TriggerMatchResult(False, spec.trigger_id, spec.kind, spec.workflow_id, {})
        ev_mode = str(event.get("mode") or spec.mode or "rewrite").strip().lower()
        if spec.mode and ev_mode != spec.mode.strip().lower():
            return TriggerMatchResult(False, spec.trigger_id, spec.kind, spec.workflow_id, {})
        return TriggerMatchResult(
            matched=True,
            trigger_id=spec.trigger_id,
            kind=spec.kind,
            workflow_id=spec.workflow_id,
            payload={
                "text": text,
                "mode": ev_mode,
                "hotkey": ev_hotkey or spec.hotkey,
            },
        )

    return TriggerMatchResult(False, spec.trigger_id, spec.kind, spec.workflow_id, {})
