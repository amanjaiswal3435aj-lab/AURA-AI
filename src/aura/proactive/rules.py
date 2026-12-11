"""Deterministic evaluator for user-configured Phase 15 automation rules."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from aura.proactive.contracts import AutomationRuleRecord
from aura.proactive.schedule import ensure_utc


def rule_is_ready(rule: AutomationRuleRecord, *, now: datetime) -> bool:
    """Return True if the rule is enabled and outside its cooldown window."""
    if not rule.enabled:
        return False
    if rule.cooldown_seconds <= 0 or rule.last_triggered_at is None:
        return True
    now_utc = ensure_utc(now)
    ready_at = ensure_utc(rule.last_triggered_at) + timedelta(seconds=rule.cooldown_seconds)
    return now_utc >= ready_at


def rule_matches_context(rule: AutomationRuleRecord, context: dict[str, Any]) -> bool:
    """Evaluate structured condition predicates against an event context dict."""
    cond = rule.condition
    if not cond:
        return True

    task_ids = cond.get("task_ids")
    if task_ids is not None:
        ctx_task_id = context.get("task_id")
        if ctx_task_id not in task_ids:
            return False

    task_kinds = cond.get("task_kinds")
    if task_kinds is not None:
        ctx_kind = context.get("task_kind")
        if ctx_kind not in task_kinds:
            return False

    min_priority = cond.get("min_priority")
    if min_priority is not None:
        ctx_prio = context.get("priority", 0)
        if not isinstance(ctx_prio, (int, float)) or ctx_prio < min_priority:
            return False

    max_hours = cond.get("within_hours")
    if max_hours is not None:
        hours_remaining = context.get("hours_remaining")
        if not isinstance(hours_remaining, (int, float)) or hours_remaining > max_hours:
            return False

    max_minutes = cond.get("within_minutes")
    if max_minutes is not None:
        minutes_remaining = context.get("minutes_remaining")
        if not isinstance(minutes_remaining, (int, float)) or minutes_remaining > max_minutes:
            return False

    required_tag = cond.get("tag")
    if required_tag is not None:
        tags = context.get("tags", ())
        if required_tag not in tags:
            return False

    return True
