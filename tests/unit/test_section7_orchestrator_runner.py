"""Unit tests for Section 7 runner orchestrating triggers, workflows, and nudges."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from aura.proactive.nudges import FollowUpTracker
from aura.proactive.runner import ProactiveSection7Runner
from aura.proactive.triggers import EventTriggerKind, EventTriggerSpec
from aura.workflows.contracts import WorkflowStepSpec
from aura.workflows.yaml_builder import compile_workflow_yaml


@pytest.mark.asyncio
async def test_runner_cron_to_morning_briefing_workflow_and_nudges(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 8, 30, tzinfo=UTC)

    def _clock() -> datetime:
        return now

    tracker = FollowUpTracker(tmp_path / "nudges.db", clock=_clock)
    tracker.add_commitment(
        text="Review release checklist",
        due_at=now + timedelta(hours=2),
        source="note",
    )

    recorded_steps: list[str] = []

    async def _run_step(step: WorkflowStepSpec, ctx: dict[str, Any]) -> dict[str, Any]:
        recorded_steps.append(step.step_id)
        return {"step": step.step_id, "weekday": ctx.get("weekday")}

    runner = ProactiveSection7Runner(
        step_executor=_run_step,
        follow_up_tracker=tracker,
    )

    compiled = compile_workflow_yaml(
        """
id: wf-morning-briefing
name: Weekday Morning Briefing
conditions:
  - field: weekday
    operator: in
    value: ["mon", "tue", "wed", "thu", "fri"]
ai_steps:
  - id: summarize_briefing
    title: Summarize Inbox, Calendar, and Weather
    prompt: Summarize unread priority emails, today's calendar, and weather.
tool_actions:
  - id: deliver_briefing
    title: Deliver Briefing
    tool: notify_user
"""
    )
    runner.register_workflow(compiled)
    runner.register_trigger(
        EventTriggerSpec(
            trigger_id="trig-morning-cron",
            kind=EventTriggerKind.SCHEDULE_CRON,
            cron="30 8 * * 1-5",
            workflow_id="wf-morning-briefing",
        )
    )

    report = await runner.dispatch_event(
        {"timestamp": now},
        context={"weekday": "tue"},
        ingest_text="I'll send the report by tomorrow.",
        ingest_source="chat",
    )

    assert len(report.matched_triggers) == 1
    assert len(report.workflow_outcomes) == 1
    assert report.workflow_outcomes[0].status == "completed"
    assert report.workflow_outcomes[0].executed_steps == ("summarize_briefing", "deliver_briefing")
    assert recorded_steps == ["summarize_briefing", "deliver_briefing"]
    assert len(report.nudges) == 1
    assert any("Review release checklist" in n.text for n in report.nudges)

    # Re-dispatched in same cron minute slot -> deduplicated
    repeat_report = await runner.dispatch_event({"timestamp": now}, context={"weekday": "tue"})
    assert repeat_report.workflow_outcomes[0].status == "skipped_duplicate"


@pytest.mark.asyncio
async def test_runner_skips_workflow_when_condition_not_met() -> None:
    runner = ProactiveSection7Runner()
    compiled = compile_workflow_yaml(
        """
id: wf-weekday-only
name: Weekday Only Flow
conditions:
  - field: weekday
    operator: in
    value: ["mon", "tue", "wed", "thu", "fri"]
tool_actions:
  - id: run_check
    tool: health_check
"""
    )
    runner.register_workflow(compiled)
    outcome = await runner.execute_compiled_workflow(compiled, context={"weekday": "sun"})
    assert outcome.status == "skipped_condition"
    assert outcome.conditions_met is False
    assert outcome.executed_steps == ()
