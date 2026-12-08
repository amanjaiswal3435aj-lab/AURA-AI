"""Immutable Pydantic contracts for Phase 12 agentic workflows, DAGs, and checkpoints."""

from collections import deque
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from aura.agent.policy import PolicyDecisionKind
from aura.tools.contracts import ToolRiskLevel
from aura.workflows.exceptions import WorkflowGraphError


class WorkflowRunStatus(StrEnum):
    """Lifecycle status of a persisted multi-step workflow run."""

    PLANNED = "planned"
    RUNNING = "running"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    PARTIALLY_COMPLETED = "partially_completed"
    FAILED = "failed"


class WorkflowStepStatus(StrEnum):
    """Execution status of one step inside a workflow run."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"
    CANCELLED = "cancelled"


class WorkflowFailurePolicy(StrEnum):
    """Recovery behavior when a workflow step fails after exhausting retries."""

    FAIL_FAST = "fail_fast"
    SKIP_DEPENDENTS = "skip_dependents"
    CONTINUE_INDEPENDENT = "continue_independent"


class PostconditionKind(StrEnum):
    """Supported deterministic postcondition verification checks."""

    STEP_SUCCEEDED = "step_succeeded"
    FILE_EXISTS = "file_exists"
    FILE_NON_EMPTY = "file_non_empty"
    OUTPUT_CONTAINS = "output_contains"


class WorkflowStepSpec(BaseModel):
    """Declarative specification for one node in a workflow dependency graph."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    step_id: str = Field(min_length=1, max_length=64)
    title: str = Field(min_length=1, max_length=200)
    tool_name: str = Field(min_length=2, max_length=64)
    arguments: dict[str, Any] = Field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    max_retries: int = Field(default=1, ge=0, le=5)
    retry_delay_seconds: float = Field(default=0.05, ge=0.0, le=10.0)
    retryable: bool | None = None
    idempotent: bool | None = None
    optional: bool = False

    @field_validator("depends_on")
    @classmethod
    def _dedupe_depends(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        seen: list[str] = []
        for dep in value:
            clean = dep.strip()
            if clean and clean not in seen:
                seen.append(clean)
        return tuple(seen)


class PostconditionSpec(BaseModel):
    """Declarative postcondition verified after workflow execution."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    check_id: str = Field(min_length=1, max_length=64)
    kind: PostconditionKind
    description: str = Field(min_length=1, max_length=240)
    step_id: str | None = Field(default=None, max_length=64)
    target_path: str | None = Field(default=None, max_length=500)
    expected_substring: str | None = Field(default=None, max_length=500)


class WorkflowDefinition(BaseModel):
    """Validated DAG workflow definition with steps, failure policy, and postconditions."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    workflow_id: str = Field(default_factory=lambda: f"wf-{uuid4().hex[:12]}")
    name: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=1000)
    steps: tuple[WorkflowStepSpec, ...] = Field(min_length=1, max_length=50)
    postconditions: tuple[PostconditionSpec, ...] = ()
    failure_policy: WorkflowFailurePolicy = WorkflowFailurePolicy.SKIP_DEPENDENTS
    require_plan_approval: bool = True
    tags: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _validate_dag(self) -> WorkflowDefinition:
        self.topological_order()
        step_ids = {s.step_id for s in self.steps}
        for pc in self.postconditions:
            if pc.step_id and pc.step_id not in step_ids:
                raise WorkflowGraphError(
                    f"Postcondition '{pc.check_id}' references unknown step '{pc.step_id}'."
                )
        return self

    def topological_order(self) -> tuple[WorkflowStepSpec, ...]:
        """Return steps in deterministic topological order or raise WorkflowGraphError."""
        by_id: dict[str, WorkflowStepSpec] = {}
        for step in self.steps:
            if step.step_id in by_id:
                raise WorkflowGraphError(f"Duplicate workflow step_id: '{step.step_id}'.")
            by_id[step.step_id] = step

        in_degree: dict[str, int] = {s.step_id: 0 for s in self.steps}
        dependents: dict[str, list[str]] = {s.step_id: [] for s in self.steps}

        for step in self.steps:
            for dep in step.depends_on:
                if dep == step.step_id:
                    raise WorkflowGraphError(f"Step '{step.step_id}' cannot depend on itself.")
                if dep not in by_id:
                    raise WorkflowGraphError(
                        f"Step '{step.step_id}' depends on unknown step '{dep}'."
                    )
                in_degree[step.step_id] += 1
                dependents[dep].append(step.step_id)

        queue: deque[str] = deque(s.step_id for s in self.steps if in_degree[s.step_id] == 0)
        ordered: list[WorkflowStepSpec] = []
        while queue:
            current = queue.popleft()
            ordered.append(by_id[current])
            for nxt in dependents[current]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if len(ordered) != len(self.steps):
            raise WorkflowGraphError("Workflow dependency graph contains a cycle.")
        return tuple(ordered)


class WorkflowConfig(BaseModel):
    """Operational safety and bounded execution limits for WorkflowEngine."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_steps_per_workflow: int = Field(default=30, ge=1, le=100)
    max_retries_per_step: int = Field(default=3, ge=0, le=5)
    require_plan_approval_for_writes: bool = True
    large_change_step_threshold: int = Field(default=2, ge=1, le=50)
    max_checkpoints_per_run: int = Field(default=100, ge=5, le=1000)


class StepPermissionPreview(BaseModel):
    """Pre-execution policy evaluation for one workflow step."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_id: str
    title: str
    tool_name: str
    depends_on: tuple[str, ...]
    tool_registered: bool
    risk_level: ToolRiskLevel | None = None
    side_effects: bool = False
    idempotent: bool = True
    policy_decision: PolicyDecisionKind
    policy_reason: str


class WorkflowPlanPreview(BaseModel):
    """Reviewable plan and permission audit produced prior to workflow execution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    workflow_id: str
    workflow_name: str
    description: str
    ordered_steps: tuple[StepPermissionPreview, ...]
    total_steps: int
    mutating_step_count: int
    approval_required_steps: tuple[str, ...]
    denied_steps: tuple[str, ...]
    requires_plan_approval: bool
    executable: bool
    summary_text: str


class WorkflowCheckpoint(BaseModel):
    """Verified state snapshot persisted after step transitions for safe resume."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    checkpoint_id: str = Field(default_factory=lambda: f"ckpt-{uuid4().hex[:12]}")
    run_id: str
    step_id: str
    step_order: int
    state_digest: str
    completed_step_ids: tuple[str, ...]
    outputs_snapshot: dict[str, dict[str, Any]]
    safe_to_resume: bool = True
    notes: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class WorkflowStepRecord(BaseModel):
    """Persisted execution record for one step in a workflow run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    step_id: str
    step_order: int
    tool_name: str
    status: WorkflowStepStatus
    attempts: int = 0
    idempotent: bool = True
    side_effects: bool = False
    arguments: dict[str, Any] = Field(default_factory=dict)
    output: dict[str, Any] | None = None
    error: str | None = None
    checkpoint_id: str | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class WorkflowRunRecord(BaseModel):
    """Persisted top-level workflow execution record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str = Field(default_factory=lambda: f"run-{uuid4().hex[:12]}")
    workflow_id: str
    workflow_name: str
    title: str
    status: WorkflowRunStatus
    plan_approved: bool = False
    failure_policy: WorkflowFailurePolicy = WorkflowFailurePolicy.SKIP_DEPENDENTS
    definition: WorkflowDefinition
    parameters: dict[str, Any] = Field(default_factory=dict)
    summary_text: str = ""
    error: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    completed_at: datetime | None = None


class PostconditionResult(BaseModel):
    """Verification outcome for one workflow postcondition."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    check_id: str
    kind: PostconditionKind
    description: str
    passed: bool
    detail: str


class WorkflowProgressEvent(BaseModel):
    """Live progress event emitted during workflow planning, execution, or recovery."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    workflow_name: str
    status: WorkflowRunStatus
    step_id: str | None = None
    step_title: str | None = None
    completed_steps: int
    total_steps: int
    percent: int = Field(ge=0, le=100)
    message: str
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))


class WorkflowExecutionResult(BaseModel):
    """Finalized outcome of a workflow execution or resume cycle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: str
    workflow_id: str
    workflow_name: str
    status: WorkflowRunStatus
    completed_steps: tuple[str, ...]
    resumed_from_checkpoint_steps: tuple[str, ...]
    incomplete_steps: tuple[str, ...]
    step_records: tuple[WorkflowStepRecord, ...]
    postcondition_results: tuple[PostconditionResult, ...]
    latest_checkpoint_id: str | None = None
    summary_text: str
