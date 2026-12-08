"""Unit tests for Phase 12A workflow DAGs, approvals, checkpoints, resume, and postconditions."""

import asyncio
from pathlib import Path

import pytest

from aura.agent.audit import AuditRepository
from aura.agent.executor import ToolExecutor
from aura.agent.policy import (
    ApprovalDecision,
    ApprovalRequest,
    DenyAllApprovalHandler,
    ExecutionLimits,
    PolicyConfig,
    PolicyEngine,
)
from aura.storage.database import DatabaseConfig, DatabaseManager
from aura.tools.base import Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.file_management import create_file_management_tools
from aura.tools.filesystem import ReadTextFileTool, SearchFilesTool
from aura.tools.registry import ToolRegistry
from aura.workflows import (
    PostconditionKind,
    PostconditionSpec,
    WorkflowApprovalRequiredError,
    WorkflowConfig,
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowFailurePolicy,
    WorkflowGraphError,
    WorkflowRunStatus,
    WorkflowStepSpec,
    WorkflowStepStatus,
)


class _ApproveAllHandler:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            approved=True,
            note="Approved in test",
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
        )


class _FlakyInput(StrictToolModel):
    label: str


class _FlakyOutput(StrictToolModel):
    attempt: int


class _FlakyTool:
    def __init__(self, *, fail_times: int = 1, retryable: bool = True) -> None:
        self.calls = 0
        self._fail_times = fail_times
        self._meta = ToolMetadata(
            name="flaky_probe",
            description="Test tool that fails deterministically before succeeding.",
            category=ToolCategory.UTILITY,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=retryable,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._meta

    @property
    def input_model(self) -> type[_FlakyInput]:
        return _FlakyInput

    @property
    def output_model(self) -> type[_FlakyOutput]:
        return _FlakyOutput

    async def execute(self, params: _FlakyInput) -> _FlakyOutput:
        self.calls += 1
        if self.calls <= self._fail_times:
            raise RuntimeError(f"Transient failure #{self.calls} for {params.label}")
        return _FlakyOutput(attempt=self.calls)


def _build_stack(tmp_path: Path, extra_tools: tuple[Tool, ...] = ()):
    approved_root = tmp_path / "workspace"
    approved_root.mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "wf.db"))
    registry = ToolRegistry()
    registry.register(SearchFilesTool((approved_root,)))
    registry.register(ReadTextFileTool((approved_root,)))
    for t in create_file_management_tools((approved_root,)):
        registry.register(t)
    for t in extra_tools:
        registry.register(t)

    policy_cfg = PolicyConfig(approved_directories=(approved_root,))
    policy = PolicyEngine(policy_cfg)
    executor = ToolExecutor(
        registry=registry,
        policy_engine=policy,
        audit_repository=AuditRepository(db),
        limits=ExecutionLimits(),
    )
    engine = WorkflowEngine(
        db=db,
        tool_registry=registry,
        policy_engine=policy,
        tool_executor=executor,
        config=WorkflowConfig(max_retries_per_step=3),
        approved_directories=(approved_root,),
    )
    return db, engine, approved_root


def test_phase12a_dag_cycle_and_missing_dependency_rejected() -> None:
    with pytest.raises(WorkflowGraphError, match="unknown step"):
        WorkflowDefinition(
            name="Bad missing dep",
            steps=(
                WorkflowStepSpec(
                    step_id="s1",
                    title="Step 1",
                    tool_name="search_files",
                    depends_on=("nonexistent",),
                ),
            ),
        )

    with pytest.raises(WorkflowGraphError, match="cycle"):
        WorkflowDefinition(
            name="Cyclic DAG",
            steps=(
                WorkflowStepSpec(
                    step_id="a",
                    title="A",
                    tool_name="search_files",
                    depends_on=("b",),
                ),
                WorkflowStepSpec(
                    step_id="b",
                    title="B",
                    tool_name="search_files",
                    depends_on=("a",),
                ),
            ),
        )


@pytest.mark.asyncio
async def test_phase12a_expense_tracker_workflow_plan_approve_execute_and_verify(
    tmp_path: Path,
) -> None:
    db, engine, approved_root = _build_stack(tmp_path)
    await db.start()
    await engine.start()
    try:
        wf = engine.plan_from_request(
            "Create a Python expense-tracking project, configure it, implement the initial "
            "application, test it, and prepare documentation.",
            root_dir=str(approved_root),
        )
        preview = engine.preview_workflow(wf)
        assert preview.executable is True
        assert preview.requires_plan_approval is True
        assert preview.mutating_step_count >= 7

        with pytest.raises(WorkflowApprovalRequiredError):
            await engine.execute_workflow(wf, plan_approved=False)

        events = []
        result = await engine.execute_workflow(
            wf,
            plan_approved=True,
            approval_handler=_ApproveAllHandler(),
            progress_callback=events.append,
        )
        assert result.status is WorkflowRunStatus.COMPLETED
        assert len(result.incomplete_steps) == 0
        assert len(result.postcondition_results) == 4
        assert all(p.passed for p in result.postcondition_results)
        assert result.latest_checkpoint_id is not None
        assert len(events) >= len(wf.steps)

        proj_dir = approved_root / "expense_tracking"
        assert (proj_dir / "pyproject.toml").is_file()
        assert (proj_dir / "src" / "expense_tracking" / "tracker.py").is_file()
        assert (proj_dir / "tests" / "test_tracker.py").is_file()
        assert (proj_dir / "README.md").is_file()
    finally:
        await engine.stop()
        await db.stop()


@pytest.mark.asyncio
async def test_phase12a_cancel_checkpoint_safe_resume_and_bounded_retries(
    tmp_path: Path,
) -> None:
    flaky = _FlakyTool(fail_times=2, retryable=True)
    db, engine, approved_root = _build_stack(tmp_path, extra_tools=(flaky,))
    await db.start()
    await engine.start()
    try:
        target_a = (approved_root / "step1.txt").as_posix()
        target_b = (approved_root / "step3.txt").as_posix()

        wf = WorkflowDefinition(
            name="Cancel, Retry, and Safe Resume Test",
            steps=(
                WorkflowStepSpec(
                    step_id="s1_write",
                    title="Write first file",
                    tool_name="write_text_file",
                    arguments={"path": target_a, "content": "alpha", "overwrite": True},
                ),
                WorkflowStepSpec(
                    step_id="s2_flaky",
                    title="Run flaky probe with retries",
                    tool_name="flaky_probe",
                    arguments={"label": "probe"},
                    depends_on=("s1_write",),
                    max_retries=3,
                    retry_delay_seconds=0.0,
                ),
                WorkflowStepSpec(
                    step_id="s3_write",
                    title="Write final file",
                    tool_name="write_text_file",
                    arguments={"path": target_b, "content": "omega", "overwrite": True},
                    depends_on=("s2_flaky",),
                ),
            ),
            postconditions=(
                PostconditionSpec(
                    check_id="pc_final_file",
                    kind=PostconditionKind.FILE_NON_EMPTY,
                    description="Final output file exists",
                    step_id="s3_write",
                    target_path=target_b,
                ),
            ),
            failure_policy=WorkflowFailurePolicy.SKIP_DEPENDENTS,
        )

        cancel_ev = asyncio.Event()

        async def _cancel_after_first(ev) -> None:
            if ev.step_id == "s1_write" and ev.completed_steps == 1:
                cancel_ev.set()

        cancelled_res = await engine.execute_workflow(
            wf,
            plan_approved=True,
            approval_handler=_ApproveAllHandler(),
            progress_callback=_cancel_after_first,
            cancel_event=cancel_ev,
        )
        assert cancelled_res.status is WorkflowRunStatus.CANCELLED
        assert cancelled_res.completed_steps == ("s1_write",)
        assert "s2_flaky" in cancelled_res.incomplete_steps
        assert cancelled_res.latest_checkpoint_id is not None

        resumed = await engine.resume_workflow(
            cancelled_res.run_id,
            approval_handler=_ApproveAllHandler(),
        )
        assert resumed.status is WorkflowRunStatus.COMPLETED
        assert resumed.resumed_from_checkpoint_steps == ("s1_write",)
        assert flaky.calls == 3
        assert all(p.passed for p in resumed.postcondition_results)
    finally:
        await engine.stop()
        await db.stop()


@pytest.mark.asyncio
async def test_phase12a_failure_recovery_skips_dependents_but_runs_independent_branch(
    tmp_path: Path,
) -> None:
    db, engine, approved_root = _build_stack(tmp_path)
    await db.start()
    await engine.start()
    try:
        independent_file = (approved_root / "independent.txt").as_posix()
        blocked_file = (approved_root / "should_not_exist.txt").as_posix()

        wf = WorkflowDefinition(
            name="Partial Failure Recovery",
            failure_policy=WorkflowFailurePolicy.SKIP_DEPENDENTS,
            steps=(
                WorkflowStepSpec(
                    step_id="failing_branch",
                    title="Attempt denied write without approval",
                    tool_name="write_text_file",
                    arguments={"path": blocked_file, "content": "x"},
                ),
                WorkflowStepSpec(
                    step_id="dependent_step",
                    title="Depends on failing branch",
                    tool_name="search_files",
                    arguments={"query": ".txt", "directory": approved_root.as_posix()},
                    depends_on=("failing_branch",),
                ),
                WorkflowStepSpec(
                    step_id="independent_step",
                    title="Independent read-only search",
                    tool_name="search_files",
                    arguments={"query": ".txt", "directory": approved_root.as_posix()},
                ),
            ),
        )

        res = await engine.execute_workflow(
            wf,
            plan_approved=True,
            approval_handler=DenyAllApprovalHandler(),
        )
        assert res.status is WorkflowRunStatus.PARTIALLY_COMPLETED
        by_id = {r.step_id: r for r in res.step_records}
        assert by_id["failing_branch"].status is WorkflowStepStatus.FAILED
        assert by_id["dependent_step"].status is WorkflowStepStatus.SKIPPED
        assert by_id["independent_step"].status is WorkflowStepStatus.SUCCEEDED
        assert not Path(independent_file).exists()
    finally:
        await engine.stop()
        await db.stop()
