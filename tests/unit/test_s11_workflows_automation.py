"""Section 11 tests: workflow persistence/validation, bounded retries/errors, approval & audit."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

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
from aura.workflows.yaml_builder import WorkflowConditionSpec, evaluate_conditions


class _ApproveAllHandler:
    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        self.requests.append(request)
        return ApprovalDecision(
            request_id=request.request_id,
            approved=True,
            note="Approved in Section 11 test",
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
        )


class _ProbeInput(StrictToolModel):
    tag: str


class _ProbeOutput(StrictToolModel):
    tag: str
    attempt: int


class _OrderAndRetryTool:
    def __init__(
        self,
        *,
        name: str,
        order_log: list[str],
        fail_times: int = 0,
        retryable: bool = True,
    ) -> None:
        self._order_log = order_log
        self._fail_times = fail_times
        self.calls = 0
        self._meta = ToolMetadata(
            name=name,
            description="Deterministic step execution and retry test tool.",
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
    def input_model(self) -> type[_ProbeInput]:
        return _ProbeInput

    @property
    def output_model(self) -> type[_ProbeOutput]:
        return _ProbeOutput

    async def execute(self, params: _ProbeInput) -> _ProbeOutput:
        self.calls += 1
        self._order_log.append(f"{params.tag}:{self.calls}")
        if self.calls <= self._fail_times:
            raise RuntimeError(f"Simulated transient failure #{self.calls} on {params.tag}")
        return _ProbeOutput(tag=params.tag, attempt=self.calls)


def _build_workflow_stack(
    tmp_path: Path,
    *,
    extra_tools: tuple[object, ...] = (),
    max_retries_per_step: int = 2,
):
    approved_root = tmp_path / "workspace"
    approved_root.mkdir(parents=True, exist_ok=True)
    db_path = tmp_path / "s11_workflows.db"
    db = DatabaseManager(DatabaseConfig(db_path=db_path))

    registry = ToolRegistry()
    registry.register(SearchFilesTool((approved_root,)))
    registry.register(ReadTextFileTool((approved_root,)))
    for tool in create_file_management_tools((approved_root,)):
        registry.register(tool)
    for tool in extra_tools:
        registry.register(tool)  # type: ignore[arg-type]

    policy = PolicyEngine(PolicyConfig(approved_directories=(approved_root,)))
    audit_repo = AuditRepository(db)
    executor = ToolExecutor(
        registry=registry,
        policy_engine=policy,
        audit_repository=audit_repo,
        limits=ExecutionLimits(),
    )
    engine = WorkflowEngine(
        db=db,
        tool_registry=registry,
        policy_engine=policy,
        tool_executor=executor,
        config=WorkflowConfig(max_retries_per_step=max_retries_per_step),
        approved_directories=(approved_root,),
    )
    return db, db_path, engine, audit_repo, approved_root


# ---------------------------------------------------------------------------
# 11.1 Workflow persistence & validation
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s11_1_workflow_validation_db_persistence_and_restart_reload(
    tmp_path: Path,
) -> None:
    # Step & DAG validation: duplicate step_id, self-dep, unknown dep, cycle, retry bounds
    with pytest.raises(WorkflowGraphError, match="Duplicate"):
        WorkflowDefinition(
            name="Dup steps",
            steps=(
                WorkflowStepSpec(step_id="s1", title="One", tool_name="search_files"),
                WorkflowStepSpec(step_id="s1", title="Two", tool_name="search_files"),
            ),
        )

    with pytest.raises(WorkflowGraphError, match="depend on itself"):
        WorkflowDefinition(
            name="Self dep",
            steps=(
                WorkflowStepSpec(
                    step_id="s1",
                    title="Self",
                    tool_name="search_files",
                    depends_on=("s1",),
                ),
            ),
        )

    with pytest.raises(ValidationError):
        WorkflowStepSpec(step_id="s1", title="Bad retries", tool_name="search_files", max_retries=9)

    # Mismatched types in YAML condition comparisons degrade cleanly to False
    assert (
        evaluate_conditions(
            (WorkflowConditionSpec(field="count", operator="gt", value=5),),
            {"count": "not-a-number"},
        )
        is False
    )

    order_log: list[str] = []
    probe = _OrderAndRetryTool(name="probe_step", order_log=order_log)
    db, db_path, engine, _audit_repo, approved_root = _build_workflow_stack(
        tmp_path,
        extra_tools=(probe,),
    )
    await db.start()
    await engine.start()
    try:
        wf = WorkflowDefinition(
            name="Persistable Workflow",
            require_plan_approval=False,
            steps=(
                WorkflowStepSpec(
                    step_id="first",
                    title="First step",
                    tool_name="probe_step",
                    arguments={"tag": "alpha"},
                ),
                WorkflowStepSpec(
                    step_id="second",
                    title="Second step",
                    tool_name="probe_step",
                    arguments={"tag": "beta"},
                    depends_on=("first",),
                ),
            ),
            postconditions=(
                PostconditionSpec(
                    check_id="pc_beta",
                    kind=PostconditionKind.OUTPUT_CONTAINS,
                    description="Second step output includes beta",
                    step_id="second",
                    expected_substring="beta",
                ),
            ),
        )
        res = await engine.execute_workflow(wf, plan_approved=True)
        assert res.status is WorkflowRunStatus.COMPLETED
        assert res.latest_checkpoint_id is not None
        assert all(pc.passed for pc in res.postcondition_results)
        run_id = res.run_id
    finally:
        await engine.stop()
        await db.stop()

    # Reopen DB in a fresh engine instance and verify persisted run, steps, checkpoint, and resume
    db2 = DatabaseManager(DatabaseConfig(db_path=db_path))
    registry2 = ToolRegistry()
    registry2.register(probe)
    policy2 = PolicyEngine(PolicyConfig(approved_directories=(approved_root,)))
    executor2 = ToolExecutor(
        registry=registry2,
        policy_engine=policy2,
        audit_repository=AuditRepository(db2),
        limits=ExecutionLimits(),
    )
    engine2 = WorkflowEngine(
        db=db2,
        tool_registry=registry2,
        policy_engine=policy2,
        tool_executor=executor2,
        approved_directories=(approved_root,),
    )
    await db2.start()
    await engine2.start()
    try:
        loaded_run = await engine2.get_run(run_id)
        assert loaded_run.status is WorkflowRunStatus.COMPLETED
        assert loaded_run.error is None
        loaded_steps = await engine2.list_steps(run_id)
        assert [s.step_id for s in loaded_steps] == ["first", "second"]
        ckpt = await engine2.get_latest_checkpoint(run_id)
        assert ckpt is not None
        assert ckpt.completed_step_ids == ("first", "second")

        # Calling resume_workflow on a completed run still verifies OUTPUT_CONTAINS postconditions
        resumed = await engine2.resume_workflow(run_id)
        assert resumed.status is WorkflowRunStatus.COMPLETED
        assert all(pc.passed for pc in resumed.postcondition_results)
    finally:
        await engine2.stop()
        await db2.stop()


# ---------------------------------------------------------------------------
# 11.2 Execution & error handling (deterministic order, bounded retries, failure reporting)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s11_2_deterministic_execution_bounded_retries_and_failure_reporting(
    tmp_path: Path,
) -> None:
    order_log: list[str] = []
    flaky_ok = _OrderAndRetryTool(name="flaky_ok", order_log=order_log, fail_times=2)
    always_fail = _OrderAndRetryTool(name="always_fail", order_log=order_log, fail_times=10)
    downstream = _OrderAndRetryTool(name="downstream_step", order_log=order_log, fail_times=0)

    # Config caps retries at 2 even if a step requests max_retries=5
    db, _db_path, engine, _audit_repo, _approved_root = _build_workflow_stack(
        tmp_path,
        extra_tools=(flaky_ok, always_fail, downstream),
        max_retries_per_step=2,
    )
    await db.start()
    await engine.start()
    try:
        wf = WorkflowDefinition(
            name="Retry and Failure Reporting",
            failure_policy=WorkflowFailurePolicy.SKIP_DEPENDENTS,
            require_plan_approval=False,
            steps=(
                WorkflowStepSpec(
                    step_id="s_downstream",
                    title="Downstream dependent",
                    tool_name="downstream_step",
                    arguments={"tag": "down"},
                    depends_on=("s_fail",),
                ),
                WorkflowStepSpec(
                    step_id="s_fail",
                    title="Always failing step",
                    tool_name="always_fail",
                    arguments={"tag": "fail"},
                    depends_on=("s_flaky",),
                    max_retries=5,
                    retry_delay_seconds=0.0,
                ),
                WorkflowStepSpec(
                    step_id="s_flaky",
                    title="Transiently flaky step",
                    tool_name="flaky_ok",
                    arguments={"tag": "flaky"},
                    max_retries=3,
                    retry_delay_seconds=0.0,
                ),
            ),
        )
        res = await engine.execute_workflow(wf, plan_approved=True)
        assert res.status is WorkflowRunStatus.PARTIALLY_COMPLETED

        # Topological order: s_flaky (3 attempts -> ok), then s_fail (3 attempts -> failed)
        assert flaky_ok.calls == 3
        assert always_fail.calls == 3  # 1 initial + 2 bounded retries (capped by WorkflowConfig)
        assert downstream.calls == 0

        by_id = {r.step_id: r for r in res.step_records}
        assert by_id["s_flaky"].status is WorkflowStepStatus.SUCCEEDED
        assert by_id["s_flaky"].attempts == 3
        assert by_id["s_fail"].status is WorkflowStepStatus.FAILED
        assert by_id["s_fail"].attempts == 3
        assert "Simulated transient failure" in (by_id["s_fail"].error or "")
        assert by_id["s_downstream"].status is WorkflowStepStatus.SKIPPED
        assert "s_fail" in (by_id["s_downstream"].error or "")

        # Persisted workflow_runs.error carries clean structured failure details
        persisted = await engine.get_run(res.run_id)
        assert persisted.status is WorkflowRunStatus.PARTIALLY_COMPLETED
        assert persisted.error is not None
        assert "s_fail" in persisted.error
        assert "s_downstream" in persisted.error
    finally:
        await engine.stop()
        await db.stop()


# ---------------------------------------------------------------------------
# 11.3 Approval & audit integration for protected steps inside workflows
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s11_3_protected_workflow_steps_enforce_approval_and_audit_logging(
    tmp_path: Path,
) -> None:
    db, _db_path, engine, audit_repo, approved_root = _build_workflow_stack(tmp_path)
    target_file = approved_root / "protected_output.txt"

    await db.start()
    await engine.start()
    try:
        protected_tool_name = "write_text_file"
        wf = WorkflowDefinition(
            name="Protected Write Workflow",
            require_plan_approval=True,
            steps=(
                WorkflowStepSpec(
                    step_id="write_file",
                    title="Write protected output file",
                    tool_name=protected_tool_name,
                    arguments={
                        "path": str(target_file),
                        "content": "audited workflow write",
                    },
                    max_retries=0,
                ),
            ),
            postconditions=(
                PostconditionSpec(
                    check_id="pc_exists",
                    kind=PostconditionKind.FILE_NON_EMPTY,
                    description="Output file exists and is non-empty",
                    target_path=str(target_file),
                ),
            ),
        )

        # 1. Plan preview flags protected write step and requires plan approval
        preview = engine.preview_workflow(wf)
        assert preview.executable is True
        assert preview.requires_plan_approval is True
        assert "write_file" in preview.approval_required_steps

        with pytest.raises(WorkflowApprovalRequiredError):
            await engine.execute_workflow(wf, plan_approved=False)
        assert not target_file.exists()

        # 2. Even with plan_approved=True, DenyAllApprovalHandler blocks the protected step
        denied_res = await engine.execute_workflow(
            wf,
            plan_approved=True,
            approval_handler=DenyAllApprovalHandler(),
        )
        assert denied_res.status is WorkflowRunStatus.FAILED
        assert not target_file.exists()

        denied_audits = await audit_repo.list_records(limit=10)
        assert any(
            entry.tool_name == protected_tool_name
            and str(entry.execution_status).lower() != "succeeded"
            for entry in denied_audits
        )

        # 3. Explicit per-step approval succeeds and records an approved audit entry
        approver = _ApproveAllHandler()
        ok_res = await engine.execute_workflow(
            wf,
            plan_approved=True,
            approval_handler=approver,
        )
        assert ok_res.status is WorkflowRunStatus.COMPLETED, ok_res.summary_text
        assert target_file.read_text(encoding="utf-8") == "audited workflow write"
        assert all(pc.passed for pc in ok_res.postcondition_results)

        recent_audits = await audit_repo.list_records(limit=10)
        assert any(
            entry.tool_name == protected_tool_name
            and str(entry.execution_status).lower() == "succeeded"
            for entry in recent_audits
        )
    finally:
        await engine.stop()
        await db.stop()
