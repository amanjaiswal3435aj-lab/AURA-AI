"""Unit tests for Section 7 YAML Workflow Builder and DAG compiler."""

from __future__ import annotations

import pytest

from aura.workflows.yaml_builder import (
    YamlWorkflowError,
    compile_workflow_yaml,
    evaluate_conditions,
)


def test_compile_weekday_morning_briefing_yaml_and_conditions() -> None:
    yaml_spec = """
id: wf-morning-briefing
name: Weekday Morning Briefing
description: Summarize unread priority emails, calendar events, and weather.
failure_policy: skip_dependents
require_plan_approval: false
tags:
  - morning
  - briefing
triggers:
  - kind: schedule
    schedule: "30 8 * * 1-5"
conditions:
  - field: weekday
    operator: in
    value: ["mon", "tue", "wed", "thu", "fri"]
ai_steps:
  - id: summarize_briefing
    title: Synthesize Morning Briefing
    prompt: Summarize unread priority emails, today's calendar, and weather.
    sources:
      - gmail.unread_priority
      - calendar.today
      - weather.current
tool_actions:
  - id: deliver_briefing
    title: Deliver Briefing Notification
    tool: notify_user
    arguments:
      channel: desktop_tray
"""

    compiled = compile_workflow_yaml(yaml_spec)
    assert compiled.definition.workflow_id == "wf-morning-briefing"
    assert compiled.definition.name == "Weekday Morning Briefing"
    assert compiled.definition.require_plan_approval is False
    assert len(compiled.triggers) == 1
    assert compiled.triggers[0].kind == "schedule"
    assert compiled.triggers[0].schedule == "30 8 * * 1-5"

    topo = compiled.definition.topological_order()
    assert [s.step_id for s in topo] == ["summarize_briefing", "deliver_briefing"]
    assert topo[1].depends_on == ("summarize_briefing",)
    assert "summarize_briefing" in compiled.ai_step_ids
    assert "deliver_briefing" in compiled.tool_step_ids

    assert evaluate_conditions(compiled.conditions, {"weekday": "tue"}) is True
    assert evaluate_conditions(compiled.conditions, {"weekday": "sun"}) is False


def test_compile_yaml_rejects_cycles_and_missing_steps() -> None:
    cyclic_yaml = """
name: Cyclic Workflow
tool_actions:
  - id: step_a
    tool: tool_one
    depends_on: [step_b]
  - id: step_b
    tool: tool_two
    depends_on: [step_a]
"""
    with pytest.raises(YamlWorkflowError):
        compile_workflow_yaml(cyclic_yaml)

    empty_steps_yaml = """
name: Empty Workflow
triggers:
  - kind: manual
"""
    with pytest.raises(YamlWorkflowError):
        compile_workflow_yaml(empty_steps_yaml)
