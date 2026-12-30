"""Section 4.7 & 4.8 tests: limits, cancellation/timeout races, lifecycle, and SessionContext."""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import Field

from aura.agent import (
    AgentEngine,
    AgentEngineConfig,
    AgentTaskStatus,
    ApprovalDecision,
    ApprovalRequest,
    AuditRepository,
    ExecutionLimitExceededError,
    ExecutionLimits,
    PlanningEngine,
    PolicyEngine,
    ToolExecutor,
)
from aura.agent.session_context import SessionContext, SessionRegistry
from aura.storage import DatabaseConfig, DatabaseManager
from aura.tools import (
    FunctionTool,
    OperationLifecycleState,
    StrictToolModel,
    ToolCategory,
    ToolInvocationRequest,
    ToolMetadata,
    ToolRegistry,
    ToolRiskLevel,
)
from aura.ui import main_window as mw_mod


class _EchoIn(StrictToolModel):
    value: str = Field(min_length=1)


class _EchoOut(StrictToolModel):
    result: str


class _LaunchIn(StrictToolModel):
    app_name: str = Field(min_length=1)
    arguments: list[str] = Field(default_factory=list)


class _LaunchOut(StrictToolModel):
    launched: str
    args: list[str]


class _SearchIn(StrictToolModel):
    query: str = Field(min_length=1)


class _SearchOut(StrictToolModel):
    status: str = "ok"
    count: int = 1


class _ApproveAll:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="test",
        )


@pytest.mark.asyncio
async def test_s4_7_cancel_during_approval_transitions_lifecycle_to_cancelled(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "approval_cancel.db"))
    await db.start()
    audit_repo = AuditRepository(db)

    entered = asyncio.Event()

    class _HangingApproval:
        async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
            entered.set()
            await asyncio.sleep(10.0)
            raise AssertionError("unreachable")

    async def _write(params: _EchoIn) -> _EchoOut:
        return _EchoOut(result=params.value)

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="write_doc",
                description="Write a local document.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
            ),
            input_model=_EchoIn,
            output_model=_EchoOut,
            handler=_write,
        )
    )
    executor = ToolExecutor(registry, PolicyEngine(), audit_repository=audit_repo)
    req = ToolInvocationRequest(tool_name="write_doc", arguments={"value": "hello"})

    try:
        task = asyncio.create_task(executor.execute(req, approval_handler=_HangingApproval()))
        await entered.wait()
        snap_mid = executor.get_operation_snapshot(req.invocation_id)
        assert snap_mid is not None
        assert snap_mid.lifecycle_state is OperationLifecycleState.APPROVAL_REQUIRED

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        snap_after = executor.get_operation_snapshot(req.invocation_id)
        assert snap_after is not None
        assert snap_after.lifecycle_state is OperationLifecycleState.CANCELLED
        assert snap_after.worker_active is False
    finally:
        await db.stop()


@pytest.mark.asyncio
async def test_s4_7_cancellation_race_preserves_reconciled_result_for_detached_worker(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "cancel_race.db"))
    await db.start()
    audit_repo = AuditRepository(db)

    started = threading.Event()
    release = threading.Event()

    def _work(val: str) -> str:
        started.set()
        release.wait(timeout=2.0)
        return f"saved:{val}"

    async def _side_effect(params: _EchoIn) -> _EchoOut:
        return _EchoOut(result=await asyncio.to_thread(_work, params.value))

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="persist_item",
                description="Persist item with side effects.",
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                timeout_seconds=5.0,
            ),
            input_model=_EchoIn,
            output_model=_EchoOut,
            handler=_side_effect,
        )
    )
    executor = ToolExecutor(registry, PolicyEngine(), audit_repository=audit_repo)
    req = ToolInvocationRequest(tool_name="persist_item", arguments={"value": "v1"})

    try:
        task = asyncio.create_task(executor.execute(req, approval_handler=_ApproveAll()))
        while not started.is_set():
            await asyncio.sleep(0.01)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        snap_cancel = executor.get_operation_snapshot(req.invocation_id)
        assert snap_cancel is not None
        assert snap_cancel.lifecycle_state is OperationLifecycleState.CANCEL_REQUESTED
        assert snap_cancel.worker_active is True

        release.set()
        await executor.wait_for_reconciliations(timeout=2.0)

        snap_done = executor.get_operation_snapshot(req.invocation_id)
        assert snap_done is not None
        assert snap_done.reconciled is True
        assert snap_done.worker_active is False
        assert snap_done.lifecycle_state is OperationLifecycleState.SUCCEEDED
        assert snap_done.reconciled_output == {"result": "saved:v1"}
    finally:
        release.set()
        await executor.wait_for_reconciliations(timeout=2.0)
        await db.stop()


@pytest.mark.asyncio
async def test_s4_7_task_timeout_and_max_steps_bounds() -> None:
    async def _slow(params: _EchoIn) -> _EchoOut:
        await asyncio.sleep(0.5)
        return _EchoOut(result=params.value)

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="slow_lookup",
                description="Slow read-only tool.",
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
                timeout_seconds=2.0,
            ),
            input_model=_EchoIn,
            output_model=_EchoOut,
            handler=_slow,
        )
    )
    limits = ExecutionLimits(max_steps_per_task=2, max_task_duration_seconds=0.1)
    executor = ToolExecutor(registry, PolicyEngine(), limits=limits)
    planner = PlanningEngine(registry, limits=limits)
    engine = AgentEngine(
        executor,
        planner=planner,
        limits=limits,
        config=AgentEngineConfig(
            use_react_loop=False, use_llm_planner=False, use_llm_synthesis=False
        ),
    )

    from aura.agent.planner import AgentTaskKind, ExecutionPlan, PlanStep, PlanStepKind, TaskGoal

    goal = TaskGoal(
        raw_request="Run slow lookup",
        objective="Run slow lookup",
        task_kind=AgentTaskKind.TOOL_ACTION,
        requires_tools=True,
        requested_tool_name="slow_lookup",
    )
    plan = ExecutionPlan(
        goal=goal,
        steps=(
            PlanStep(
                step_id="s1",
                description="Call slow lookup",
                kind=PlanStepKind.TOOL_CALL,
                tool_name="slow_lookup",
                arguments={"value": "ping"},
            ),
        ),
    )
    too_many_steps = ExecutionPlan(
        goal=goal,
        steps=tuple(
            PlanStep(
                step_id=f"s{i}",
                description=f"Step {i}",
                kind=PlanStepKind.TOOL_CALL,
                tool_name="slow_lookup",
                arguments={"value": "ping"},
            )
            for i in range(1, 4)
        ),
    )
    with pytest.raises(ExecutionLimitExceededError, match="max_steps_per_task"):
        planner.validate_plan(too_many_steps)

    with pytest.raises(ExecutionLimitExceededError, match="duration limit"):
        await engine.run("Run slow lookup", plan=plan)


def test_s4_8_session_context_atomic_persistence_corrupt_recovery_and_mainwindow_sync(
    tmp_path: Path,
) -> None:
    reg = SessionRegistry(storage_dir=tmp_path)
    ctx = reg.get_or_create("sess-1")
    ctx.record_browser_open(
        app_name="chrome.exe",
        url="https://www.youtube.com/",
        hwnd=4242,
    )
    ctx.record_search_query("O'Reilly Python")
    ctx.active_project_dir = "D:/AURA AI"
    ctx.record_file_touch("D:/AURA AI/src/aura/agent/engine.py")
    reg.save(ctx)

    # Verify real SessionContext formats cleanly in MainWindow active target indicator
    summary = mw_mod.format_active_session_target(ctx)
    assert "Chrome #4242" in summary
    assert "O'Reilly Python" in summary
    assert "D:/AURA AI" in summary

    # Follow-up action carries query + encoded URL safely
    followup = ctx.build_followup_browser_action("search 'O'Reilly asyncio'")
    assert followup is not None
    assert followup["query"] == "O'Reilly asyncio"
    assert "youtube.com/results?search_query=" in followup["url"]

    # Fresh registry reloads persisted last_search_query and active target
    reg2 = SessionRegistry(storage_dir=tmp_path)
    reloaded = reg2.get_or_create("sess-1")
    assert reloaded.last_search_query == "O'Reilly Python"
    assert reloaded.active_hwnd == 4242
    assert reloaded.active_project_path == "D:/AURA AI"

    # Reset via MainWindow clears real SessionContext cleanly
    mw_mod.reset_active_session_target(reloaded)
    assert mw_mod.format_active_session_target(reloaded) == "Target: none"
    assert reloaded.last_search_query is None

    # Corrupt JSON on disk recovers cleanly instead of crashing
    (tmp_path / "corrupt-sess.json").write_text("{not valid json", encoding="utf-8")
    recovered = reg2.get_or_create("corrupt-sess")
    assert isinstance(recovered, SessionContext)
    assert recovered.session_id == "corrupt-sess"
    assert recovered.last_search_query is None


@pytest.mark.asyncio
async def test_s4_8_multi_turn_agent_tracks_active_browser_and_last_search_query(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launched_calls: list[tuple[str, list[str]]] = []

    async def _launch(params: _LaunchIn) -> _LaunchOut:
        launched_calls.append((params.app_name, list(params.arguments)))
        return _LaunchOut(launched=params.app_name, args=list(params.arguments))

    async def _mem_search(params: _SearchIn) -> _SearchOut:
        return _SearchOut(status="ok", count=1)

    import aura.agent.engine as eng_mod

    monkeypatch.setattr(
        eng_mod,
        "resolve_or_focus_browser_hwnd",
        lambda *, app_name, stored_hwnd=None: {"hwnd": 7777, "focused": True},
    )
    monkeypatch.setattr(
        eng_mod,
        "type_search_in_browser_window",
        lambda **kwargs: {"typed": False},
    )

    registry = ToolRegistry()
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="launch_application",
                description="Launch desktop or browser application.",
                category=ToolCategory.SYSTEM,
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
            ),
            input_model=_LaunchIn,
            output_model=_LaunchOut,
            handler=_launch,
        )
    )
    registry.register(
        FunctionTool(
            metadata=ToolMetadata(
                name="memory_search",
                description="Search local memory.",
                category=ToolCategory.SYSTEM,
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
            ),
            input_model=_SearchIn,
            output_model=_SearchOut,
            handler=_mem_search,
        )
    )

    executor = ToolExecutor(registry, PolicyEngine())
    engine = AgentEngine(
        executor,
        config=AgentEngineConfig(
            use_react_loop=False, use_llm_planner=False, use_llm_synthesis=False
        ),
    )
    sid = uuid4()

    # Turn 1: seed active browser target by launching Chrome with YouTube
    from aura.agent.planner import AgentTaskKind, ExecutionPlan, PlanStep, PlanStepKind, TaskGoal

    t1_goal = TaskGoal(
        raw_request="Open YouTube",
        objective="Open YouTube",
        task_kind=AgentTaskKind.TOOL_ACTION,
        requires_tools=True,
        requested_tool_name="launch_application",
    )
    t1_plan = ExecutionPlan(
        goal=t1_goal,
        steps=(
            PlanStep(
                step_id="step_1",
                description="Open YouTube in Chrome",
                kind=PlanStepKind.TOOL_CALL,
                tool_name="launch_application",
                arguments={"app_name": "chrome.exe", "arguments": ["https://www.youtube.com/"]},
            ),
        ),
    )
    r1 = await engine.run("Open YouTube", plan=t1_plan, session_id=sid)
    assert r1.status is AgentTaskStatus.COMPLETED

    ctx = engine.session_registry.get_or_create(str(sid))
    assert ctx.browser is not None
    assert ctx.browser.hwnd == 7777

    # Turn 2: follow-up search against active YouTube session preserves site URL & last_search_query
    r2 = await engine.run("search Python asyncio tutorial", session_id=sid)
    assert r2.status is AgentTaskStatus.COMPLETED
    assert ctx.last_search_query == "Python asyncio tutorial"
    assert len(launched_calls) == 2
    assert launched_calls[1][0] == "chrome.exe"
    assert "youtube.com/results?search_query=Python+asyncio+tutorial" in launched_calls[1][1][0]
