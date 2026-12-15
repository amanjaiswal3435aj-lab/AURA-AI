"""Orchestrator runner for Section 7 triggers, YAML workflows, and follow-up nudges."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from aura.proactive.nudges import FollowUpTracker, NudgeAlert
from aura.proactive.triggers import (
    EventTriggerSpec,
    TriggerMatchResult,
    evaluate_event_trigger,
)
from aura.workflows.contracts import WorkflowStepSpec
from aura.workflows.yaml_builder import CompiledYamlWorkflow, evaluate_conditions

StepExecutorFn = Callable[[WorkflowStepSpec, dict[str, Any]], Awaitable[Any] | Any]


@dataclass(frozen=True)
class WorkflowRunOutcome:
    """Outcome of attempting to execute a compiled YAML workflow."""

    workflow_id: str
    status: str
    conditions_met: bool
    executed_steps: tuple[str, ...] = ()
    outputs: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None


@dataclass(frozen=True)
class RunnerCycleReport:
    """Summary of one event dispatch or tick cycle across Section 7."""

    matched_triggers: tuple[TriggerMatchResult, ...]
    workflow_outcomes: tuple[WorkflowRunOutcome, ...]
    nudges: tuple[NudgeAlert, ...]


class ProactiveSection7Runner:
    """Coordinates event triggers, condition-gated YAML workflows, and nudges."""

    def __init__(
        self,
        *,
        step_executor: StepExecutorFn | None = None,
        follow_up_tracker: FollowUpTracker | None = None,
    ) -> None:
        self._triggers: dict[str, EventTriggerSpec] = {}
        self._workflows: dict[str, CompiledYamlWorkflow] = {}
        self._step_executor: StepExecutorFn = step_executor or _default_step_executor
        self._tracker = follow_up_tracker
        self._seen_fire_keys: set[str] = set()

    def register_trigger(self, trigger: EventTriggerSpec) -> None:
        """Register or replace an event-driven trigger rule."""
        self._triggers[trigger.trigger_id] = trigger

    def register_workflow(self, workflow: CompiledYamlWorkflow) -> None:
        """Register or replace a compiled YAML workflow by workflow_id."""
        self._workflows[workflow.definition.workflow_id] = workflow

    async def execute_compiled_workflow(
        self,
        workflow: CompiledYamlWorkflow,
        *,
        context: dict[str, Any] | None = None,
        dedupe_key: str | None = None,
    ) -> WorkflowRunOutcome:
        """Evaluate workflow conditions and execute steps in topological order."""
        wf_id = workflow.definition.workflow_id
        if dedupe_key is not None and dedupe_key in self._seen_fire_keys:
            return WorkflowRunOutcome(
                workflow_id=wf_id,
                status="skipped_duplicate",
                conditions_met=True,
                reason=f"Duplicate trigger key '{dedupe_key}' already dispatched.",
            )

        ctx: dict[str, Any] = dict(context or {})
        if not evaluate_conditions(workflow.conditions, ctx):
            return WorkflowRunOutcome(
                workflow_id=wf_id,
                status="skipped_condition",
                conditions_met=False,
                reason="Workflow conditions did not match execution context.",
            )

        if dedupe_key is not None:
            self._seen_fire_keys.add(dedupe_key)

        executed: list[str] = []
        outputs: dict[str, Any] = {}
        ordered_steps = workflow.definition.topological_order()

        for step in ordered_steps:
            step_ctx = {**ctx, "prior_outputs": dict(outputs)}
            res = self._step_executor(step, step_ctx)
            if inspect.isawaitable(res):
                res = await res
            executed.append(step.step_id)
            outputs[step.step_id] = res

        return WorkflowRunOutcome(
            workflow_id=wf_id,
            status="completed",
            conditions_met=True,
            executed_steps=tuple(executed),
            outputs=outputs,
        )

    async def dispatch_event(
        self,
        event: dict[str, Any],
        *,
        context: dict[str, Any] | None = None,
        ingest_text: str | None = None,
        ingest_source: str = "chat",
    ) -> RunnerCycleReport:
        """Evaluate triggers, run matching workflows, and collect due nudges."""
        base_ctx: dict[str, Any] = dict(context or {})
        matched: list[TriggerMatchResult] = []
        outcomes: list[WorkflowRunOutcome] = []

        for spec in self._triggers.values():
            result = evaluate_event_trigger(spec, event)
            if not result.matched:
                continue
            matched.append(result)
            if not result.workflow_id:
                continue
            compiled = self._workflows.get(result.workflow_id)
            if compiled is None:
                continue

            merged_ctx = {**base_ctx, **result.payload}
            slot = result.payload.get("slot")
            file_path = result.payload.get("file_path")
            dedupe_key = (
                f"{spec.trigger_id}:{slot or file_path or ''}" if (slot or file_path) else None
            )

            outcome = await self.execute_compiled_workflow(
                compiled,
                context=merged_ctx,
                dedupe_key=dedupe_key,
            )
            outcomes.append(outcome)

        if self._tracker is not None and ingest_text:
            self._tracker.ingest_text(ingest_text, source=ingest_source)

        nudges: tuple[NudgeAlert, ...] = ()
        if self._tracker is not None:
            nudges = tuple(self._tracker.collect_due_nudges())

        return RunnerCycleReport(
            matched_triggers=tuple(matched),
            workflow_outcomes=tuple(outcomes),
            nudges=nudges,
        )


def _default_step_executor(step: WorkflowStepSpec, _ctx: dict[str, Any]) -> dict[str, Any]:
    return {
        "step_id": step.step_id,
        "tool_name": step.tool_name,
        "status": "ok",
    }
