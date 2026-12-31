"""Controlled Phase 12 Workflow Engine with DAG, approvals, checkpoints, and resume."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aura.agent.executor import ToolExecutor
from aura.agent.policy import (
    ApprovalHandler,
    DenyAllApprovalHandler,
    PolicyDecisionKind,
    PolicyEngine,
)
from aura.core.lifecycle import LifecycleComponent
from aura.storage.database import DatabaseManager
from aura.tools.contracts import ToolExecutionStatus, ToolInvocationRequest
from aura.tools.path_security import normalize_approved_roots, resolve_approved_path
from aura.tools.registry import ToolRegistry
from aura.workflows.contracts import (
    PostconditionKind,
    PostconditionResult,
    StepPermissionPreview,
    WorkflowCheckpoint,
    WorkflowConfig,
    WorkflowDefinition,
    WorkflowExecutionResult,
    WorkflowFailurePolicy,
    WorkflowPlanPreview,
    WorkflowProgressEvent,
    WorkflowRunRecord,
    WorkflowRunStatus,
    WorkflowStepRecord,
    WorkflowStepSpec,
    WorkflowStepStatus,
)
from aura.workflows.exceptions import (
    WorkflowApprovalRequiredError,
    WorkflowCheckpointError,
    WorkflowError,
    WorkflowStateError,
)
from aura.workflows.repository import WorkflowRepository, compute_checkpoint_digest
from aura.workflows.templates import (
    WorkflowTemplateRegistry,
    build_builtin_template_registry,
    plan_workflow_from_request,
)

WorkflowProgressCallback = Callable[[WorkflowProgressEvent], Awaitable[None] | None]

_TRANSIENT_STATUSES = frozenset({ToolExecutionStatus.TIMED_OUT})


class WorkflowEngine(LifecycleComponent):
    """Lifecycle-managed multi-step workflow orchestrator with checkpoints and postconditions."""

    def __init__(
        self,
        *,
        db: DatabaseManager,
        tool_registry: ToolRegistry,
        policy_engine: PolicyEngine,
        tool_executor: ToolExecutor,
        config: WorkflowConfig | None = None,
        approved_directories: tuple[Path, ...] = (),
        template_registry: WorkflowTemplateRegistry | None = None,
    ) -> None:
        self._db = db
        self._repo = WorkflowRepository(db)
        self._registry = tool_registry
        self._policy = policy_engine
        self._executor = tool_executor
        self._config = config or WorkflowConfig()
        self._approved_dirs = approved_directories
        self._templates = template_registry or build_builtin_template_registry()
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._started = False

    @property
    def name(self) -> str:
        return "workflow_engine"

    @property
    def is_started(self) -> bool:
        return self._started

    @property
    def config(self) -> WorkflowConfig:
        return self._config

    @property
    def template_registry(self) -> WorkflowTemplateRegistry:
        return self._templates

    async def start(self) -> None:
        self._started = True

    async def stop(self) -> None:
        for ev in self._cancel_events.values():
            ev.set()
        self._cancel_events.clear()
        self._started = False

    def _lookup_tool(self, tool_name: str) -> Any | None:
        try:
            return self._registry.get(tool_name)
        except Exception:
            return None

    def _require_started(self) -> None:
        if not self._started:
            raise WorkflowStateError("WorkflowEngine is not started.")

    def plan_from_request(
        self,
        request_text: str,
        *,
        root_dir: str = ".",
    ) -> WorkflowDefinition:
        """Build a multi-step WorkflowDefinition from a natural-language request."""
        return plan_workflow_from_request(
            request_text,
            root_dir=root_dir,
            registry=self._templates,
        )

    def preview_workflow(self, definition: WorkflowDefinition) -> WorkflowPlanPreview:
        """Validate DAG, inspect tool permissions, and build a reviewable execution plan."""
        ordered = definition.topological_order()
        if len(ordered) > self._config.max_steps_per_workflow:
            raise WorkflowError(
                f"Workflow defines {len(ordered)} steps, exceeding limit "
                f"{self._config.max_steps_per_workflow}."
            )

        previews: list[StepPermissionPreview] = []
        mutating_count = 0
        approval_steps: list[str] = []
        denied_steps: list[str] = []

        for step in ordered:
            tool = self._lookup_tool(step.tool_name)
            if tool is None:
                denied_steps.append(step.step_id)
                previews.append(
                    StepPermissionPreview(
                        step_id=step.step_id,
                        title=step.title,
                        tool_name=step.tool_name,
                        depends_on=step.depends_on,
                        tool_registered=False,
                        policy_decision=PolicyDecisionKind.DENY,
                        policy_reason=f"Tool '{step.tool_name}' is not registered.",
                    )
                )
                continue

            meta = tool.metadata
            if meta.side_effects:
                mutating_count += 1
            decision = self._policy.evaluate(meta, step.arguments)
            if decision.decision is PolicyDecisionKind.REQUIRE_APPROVAL:
                approval_steps.append(step.step_id)
            elif decision.decision is PolicyDecisionKind.DENY:
                denied_steps.append(step.step_id)

            previews.append(
                StepPermissionPreview(
                    step_id=step.step_id,
                    title=step.title,
                    tool_name=step.tool_name,
                    depends_on=step.depends_on,
                    tool_registered=True,
                    risk_level=meta.risk_level,
                    side_effects=meta.side_effects,
                    idempotent=(
                        step.idempotent if step.idempotent is not None else meta.idempotent
                    ),
                    policy_decision=decision.decision,
                    policy_reason=decision.reason,
                )
            )

        requires_plan_approval = definition.require_plan_approval or (
            self._config.require_plan_approval_for_writes
            and (
                mutating_count > 0
                or len(ordered) >= self._config.large_change_step_threshold
                or len(approval_steps) > 0
            )
        )
        executable = len(denied_steps) == 0
        summary = (
            f"Plan '{definition.name}': {len(ordered)} steps "
            f"({mutating_count} mutating, {len(approval_steps)} approval-gated, "
            f"{len(denied_steps)} denied)."
        )
        return WorkflowPlanPreview(
            workflow_id=definition.workflow_id,
            workflow_name=definition.name,
            description=definition.description,
            ordered_steps=tuple(previews),
            total_steps=len(ordered),
            mutating_step_count=mutating_count,
            approval_required_steps=tuple(approval_steps),
            denied_steps=tuple(denied_steps),
            requires_plan_approval=requires_plan_approval,
            executable=executable,
            summary_text=summary,
        )

    def cancel_run(self, run_id: str) -> bool:
        """Signal cooperative cancellation for an active workflow run."""
        ev = self._cancel_events.get(run_id)
        if ev is None:
            return False
        ev.set()
        return True

    async def get_run(self, run_id: str) -> WorkflowRunRecord:
        self._require_started()
        return await self._repo.get_run(run_id)

    async def list_runs(self, *, limit: int = 50) -> tuple[WorkflowRunRecord, ...]:
        self._require_started()
        return await self._repo.list_runs(limit=limit)

    async def list_steps(self, run_id: str) -> tuple[WorkflowStepRecord, ...]:
        self._require_started()
        return await self._repo.list_steps(run_id)

    async def get_latest_checkpoint(self, run_id: str) -> WorkflowCheckpoint | None:
        self._require_started()
        return await self._repo.get_latest_checkpoint(run_id)

    async def execute_workflow(
        self,
        definition: WorkflowDefinition,
        *,
        plan_approved: bool = False,
        approval_handler: ApprovalHandler | None = None,
        progress_callback: WorkflowProgressCallback | None = None,
        parameters: dict[str, Any] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> WorkflowExecutionResult:
        """Verify approval, execute DAG steps with checkpoints, and check postconditions."""
        self._require_started()
        preview = self.preview_workflow(definition)
        if preview.requires_plan_approval and not plan_approved:
            raise WorkflowApprovalRequiredError(
                f"Workflow '{definition.name}' requires explicit plan approval before execution "
                f"({preview.mutating_step_count} mutating steps)."
            )

        ordered = definition.topological_order()
        run = WorkflowRunRecord(
            workflow_id=definition.workflow_id,
            workflow_name=definition.name,
            title=definition.name,
            status=WorkflowRunStatus.RUNNING,
            plan_approved=plan_approved,
            failure_policy=definition.failure_policy,
            definition=definition,
            parameters=dict(parameters or {}),
        )
        initial_steps: list[WorkflowStepRecord] = []
        for idx, step in enumerate(ordered):
            tool = self._lookup_tool(step.tool_name)
            meta = tool.metadata if tool is not None else None
            initial_steps.append(
                WorkflowStepRecord(
                    run_id=run.run_id,
                    step_id=step.step_id,
                    step_order=idx,
                    tool_name=step.tool_name,
                    status=WorkflowStepStatus.PENDING,
                    attempts=0,
                    idempotent=(
                        step.idempotent
                        if step.idempotent is not None
                        else (meta.idempotent if meta is not None else True)
                    ),
                    side_effects=meta.side_effects if meta is not None else False,
                    arguments=dict(step.arguments),
                )
            )
        await self._repo.create_run(run, tuple(initial_steps))
        return await self._run_loop(
            run=run,
            ordered_steps=ordered,
            step_records={s.step_id: s for s in initial_steps},
            completed_outputs={},
            resumed_from_checkpoint_steps=(),
            approval_handler=approval_handler or DenyAllApprovalHandler(),
            progress_callback=progress_callback,
            cancel_event=cancel_event,
        )

    async def resume_workflow(
        self,
        run_id: str,
        *,
        approval_handler: ApprovalHandler | None = None,
        progress_callback: WorkflowProgressCallback | None = None,
        approved_non_idempotent_steps: tuple[str, ...] = (),
        cancel_event: asyncio.Event | None = None,
    ) -> WorkflowExecutionResult:
        """Safely resume an interrupted, cancelled, or partially failed run from checkpoint."""
        self._require_started()
        run = await self._repo.get_run(run_id)
        if run.status is WorkflowRunStatus.COMPLETED:
            steps = await self._repo.list_steps(run_id)
            ckpt = await self._repo.get_latest_checkpoint(run_id)
            completed_outputs = (
                dict(ckpt.outputs_snapshot)
                if ckpt is not None
                else {s.step_id: dict(s.output) for s in steps if s.output is not None}
            )
            post = self._verify_postconditions(run.definition, steps, completed_outputs)
            return WorkflowExecutionResult(
                run_id=run.run_id,
                workflow_id=run.workflow_id,
                workflow_name=run.workflow_name,
                status=run.status,
                completed_steps=tuple(
                    s.step_id for s in steps if s.status is WorkflowStepStatus.SUCCEEDED
                ),
                resumed_from_checkpoint_steps=tuple(
                    s.step_id for s in steps if s.status is WorkflowStepStatus.SUCCEEDED
                ),
                incomplete_steps=(),
                step_records=steps,
                postcondition_results=post,
                latest_checkpoint_id=ckpt.checkpoint_id if ckpt else None,
                summary_text=run.summary_text or "Workflow already completed.",
            )

        checkpoint = await self._repo.get_latest_checkpoint(run_id)
        if checkpoint is not None and not checkpoint.safe_to_resume:
            raise WorkflowCheckpointError(
                f"Checkpoint '{checkpoint.checkpoint_id}' is marked unsafe to resume."
            )

        ordered = run.definition.topological_order()
        existing_steps = {s.step_id: s for s in await self._repo.list_steps(run_id)}
        completed_outputs: dict[str, dict[str, Any]] = (
            dict(checkpoint.outputs_snapshot) if checkpoint is not None else {}
        )
        resumed_ids: list[str] = []
        approved_unsafe = set(approved_non_idempotent_steps)

        for step in ordered:
            rec = existing_steps[step.step_id]
            if rec.status is WorkflowStepStatus.SUCCEEDED:
                resumed_ids.append(step.step_id)
                if step.step_id not in completed_outputs and rec.output is not None:
                    completed_outputs[step.step_id] = dict(rec.output)
                continue

            if (
                rec.status is WorkflowStepStatus.RUNNING
                and rec.side_effects
                and not rec.idempotent
                and step.step_id not in approved_unsafe
            ):
                blocked = rec.model_copy(
                    update={
                        "status": WorkflowStepStatus.FAILED,
                        "error": (
                            f"Step '{step.step_id}' was interrupted mid-flight with "
                            "non-idempotent side effects; explicit resume approval required."
                        ),
                        "updated_at": datetime.now(UTC),
                    }
                )
                existing_steps[step.step_id] = blocked
                await self._repo.save_step_and_checkpoint(blocked, None)
            elif rec.status in (
                WorkflowStepStatus.CANCELLED,
                WorkflowStepStatus.FAILED,
                WorkflowStepStatus.SKIPPED,
                WorkflowStepStatus.RUNNING,
            ):
                reset = rec.model_copy(
                    update={
                        "status": WorkflowStepStatus.PENDING,
                        "error": None,
                        "updated_at": datetime.now(UTC),
                    }
                )
                existing_steps[step.step_id] = reset
                await self._repo.save_step_and_checkpoint(reset, None)

        await self._repo.update_run_status(run_id, status=WorkflowRunStatus.RUNNING)
        return await self._run_loop(
            run=run,
            ordered_steps=ordered,
            step_records=existing_steps,
            completed_outputs=completed_outputs,
            resumed_from_checkpoint_steps=tuple(resumed_ids),
            approval_handler=approval_handler or DenyAllApprovalHandler(),
            progress_callback=progress_callback,
            cancel_event=cancel_event,
        )

    async def _emit(
        self,
        cb: WorkflowProgressCallback | None,
        event: WorkflowProgressEvent,
    ) -> None:
        if cb is None:
            return
        res = cb(event)
        if asyncio.iscoroutine(res):
            await res

    async def _run_loop(
        self,
        *,
        run: WorkflowRunRecord,
        ordered_steps: tuple[WorkflowStepSpec, ...],
        step_records: dict[str, WorkflowStepRecord],
        completed_outputs: dict[str, dict[str, Any]],
        resumed_from_checkpoint_steps: tuple[str, ...],
        approval_handler: ApprovalHandler,
        progress_callback: WorkflowProgressCallback | None,
        cancel_event: asyncio.Event | None,
    ) -> WorkflowExecutionResult:
        ev = cancel_event or asyncio.Event()
        self._cancel_events[run.run_id] = ev
        total = len(ordered_steps)
        latest_ckpt = await self._repo.get_latest_checkpoint(run.run_id)
        halted_early = False
        cancelled = False

        try:
            for idx, step in enumerate(ordered_steps):
                rec = step_records[step.step_id]
                if rec.status is WorkflowStepStatus.SUCCEEDED:
                    continue
                if rec.status is WorkflowStepStatus.FAILED:
                    if run.definition.failure_policy is WorkflowFailurePolicy.FAIL_FAST:
                        halted_early = True
                    continue

                if ev.is_set():
                    cancelled = True
                    break

                unmet_deps = [
                    dep
                    for dep in step.depends_on
                    if step_records[dep].status is not WorkflowStepStatus.SUCCEEDED
                ]
                if halted_early or unmet_deps:
                    joined_deps = ", ".join(unmet_deps)
                    reason = (
                        "Skipped due to earlier workflow halt."
                        if halted_early
                        else f"Skipped because dependencies failed: {joined_deps}."
                    )
                    skipped = rec.model_copy(
                        update={
                            "status": WorkflowStepStatus.SKIPPED,
                            "error": reason,
                            "updated_at": datetime.now(UTC),
                        }
                    )
                    step_records[step.step_id] = skipped
                    await self._repo.save_step_and_checkpoint(skipped, None)
                    continue

                done_before = sum(
                    1 for s in step_records.values() if s.status is WorkflowStepStatus.SUCCEEDED
                )
                await self._emit(
                    progress_callback,
                    WorkflowProgressEvent(
                        run_id=run.run_id,
                        workflow_name=run.workflow_name,
                        status=WorkflowRunStatus.RUNNING,
                        step_id=step.step_id,
                        step_title=step.title,
                        completed_steps=done_before,
                        total_steps=total,
                        percent=int((done_before / total) * 100),
                        message=f"Executing step {idx + 1}/{total}: {step.title}",
                    ),
                )

                running_rec = rec.model_copy(
                    update={
                        "status": WorkflowStepStatus.RUNNING,
                        "updated_at": datetime.now(UTC),
                    }
                )
                step_records[step.step_id] = running_rec
                await self._repo.save_step_and_checkpoint(running_rec, None)

                final_rec = await self._execute_step_with_retries(
                    run=run,
                    step=step,
                    current=running_rec,
                    approval_handler=approval_handler,
                    cancel_event=ev,
                )
                step_records[step.step_id] = final_rec

                if final_rec.status is WorkflowStepStatus.CANCELLED:
                    await self._repo.save_step_and_checkpoint(final_rec, None)
                    cancelled = True
                    break

                if final_rec.status is WorkflowStepStatus.SUCCEEDED:
                    completed_outputs[step.step_id] = dict(final_rec.output or {})
                    completed_ids = tuple(
                        s.step_id
                        for s in ordered_steps
                        if step_records[s.step_id].status is WorkflowStepStatus.SUCCEEDED
                    )
                    digest = compute_checkpoint_digest(
                        run_id=run.run_id,
                        step_id=step.step_id,
                        completed_step_ids=completed_ids,
                        outputs_snapshot=completed_outputs,
                    )
                    ckpt = WorkflowCheckpoint(
                        run_id=run.run_id,
                        step_id=step.step_id,
                        step_order=idx,
                        state_digest=digest,
                        completed_step_ids=completed_ids,
                        outputs_snapshot=dict(completed_outputs),
                        safe_to_resume=True,
                        notes=f"Checkpoint saved after '{step.step_id}'.",
                    )
                    final_with_ckpt = final_rec.model_copy(
                        update={"checkpoint_id": ckpt.checkpoint_id}
                    )
                    step_records[step.step_id] = final_with_ckpt
                    await self._repo.save_step_and_checkpoint(final_with_ckpt, ckpt)
                    latest_ckpt = ckpt

                    done_now = len(completed_ids)
                    await self._emit(
                        progress_callback,
                        WorkflowProgressEvent(
                            run_id=run.run_id,
                            workflow_name=run.workflow_name,
                            status=WorkflowRunStatus.RUNNING,
                            step_id=step.step_id,
                            step_title=step.title,
                            completed_steps=done_now,
                            total_steps=total,
                            percent=int((done_now / total) * 100),
                            message=f"Checkpoint saved ({done_now}/{total}): {step.title}",
                        ),
                    )
                else:
                    await self._repo.save_step_and_checkpoint(final_rec, None)
                    if (
                        not step.optional
                        and run.definition.failure_policy is WorkflowFailurePolicy.FAIL_FAST
                    ):
                        halted_early = True

            if cancelled:
                for step in ordered_steps:
                    r = step_records[step.step_id]
                    if r.status is WorkflowStepStatus.PENDING:
                        c_rec = r.model_copy(
                            update={
                                "status": WorkflowStepStatus.CANCELLED,
                                "error": "Workflow cancelled before step execution.",
                                "updated_at": datetime.now(UTC),
                            }
                        )
                        step_records[step.step_id] = c_rec
                        await self._repo.save_step_and_checkpoint(c_rec, None)
        except asyncio.CancelledError:
            cancelled = True
            for step in ordered_steps:
                r = step_records[step.step_id]
                if r.status in (WorkflowStepStatus.PENDING, WorkflowStepStatus.RUNNING):
                    c_rec = r.model_copy(
                        update={
                            "status": WorkflowStepStatus.CANCELLED,
                            "error": "Workflow task cancelled.",
                            "updated_at": datetime.now(UTC),
                        }
                    )
                    step_records[step.step_id] = c_rec
                    await self._repo.save_step_and_checkpoint(c_rec, None)
        finally:
            self._cancel_events.pop(run.run_id, None)

        ordered_records = tuple(step_records[s.step_id] for s in ordered_steps)
        completed_list = tuple(
            r.step_id for r in ordered_records if r.status is WorkflowStepStatus.SUCCEEDED
        )
        incomplete_list = tuple(
            r.step_id for r in ordered_records if r.status is not WorkflowStepStatus.SUCCEEDED
        )
        post_results = self._verify_postconditions(
            run.definition,
            ordered_records,
            completed_outputs,
        )
        all_post_ok = all(p.passed for p in post_results)

        if cancelled:
            final_status = WorkflowRunStatus.CANCELLED
        elif len(incomplete_list) == 0 and all_post_ok:
            final_status = WorkflowRunStatus.COMPLETED
        elif len(completed_list) > 0:
            final_status = WorkflowRunStatus.PARTIALLY_COMPLETED
        else:
            final_status = WorkflowRunStatus.FAILED

        summary_text = self._build_summary(
            definition=run.definition,
            status=final_status,
            ordered_records=ordered_records,
            resumed_ids=resumed_from_checkpoint_steps,
            post_results=post_results,
        )
        run_error: str | None = None
        if final_status is not WorkflowRunStatus.COMPLETED:
            error_parts = [
                f"{r.step_id}: {r.error or r.status.value}"
                for r in ordered_records
                if r.status is not WorkflowStepStatus.SUCCEEDED
            ]
            if not error_parts:
                error_parts = [
                    f"postcondition '{p.check_id}': {p.detail}"
                    for p in post_results
                    if not p.passed
                ]
            if error_parts:
                run_error = "; ".join(error_parts)
        await self._repo.update_run_status(
            run.run_id,
            status=final_status,
            summary_text=summary_text,
            error=run_error,
            completed=(final_status is WorkflowRunStatus.COMPLETED),
        )
        await self._emit(
            progress_callback,
            WorkflowProgressEvent(
                run_id=run.run_id,
                workflow_name=run.workflow_name,
                status=final_status,
                completed_steps=len(completed_list),
                total_steps=total,
                percent=int((len(completed_list) / total) * 100),
                message=summary_text,
            ),
        )
        return WorkflowExecutionResult(
            run_id=run.run_id,
            workflow_id=run.workflow_id,
            workflow_name=run.workflow_name,
            status=final_status,
            completed_steps=completed_list,
            resumed_from_checkpoint_steps=resumed_from_checkpoint_steps,
            incomplete_steps=incomplete_list,
            step_records=ordered_records,
            postcondition_results=post_results,
            latest_checkpoint_id=latest_ckpt.checkpoint_id if latest_ckpt else None,
            summary_text=summary_text,
        )

    async def _execute_step_with_retries(
        self,
        *,
        run: WorkflowRunRecord,
        step: WorkflowStepSpec,
        current: WorkflowStepRecord,
        approval_handler: ApprovalHandler,
        cancel_event: asyncio.Event,
    ) -> WorkflowStepRecord:
        tool = self._lookup_tool(step.tool_name)
        if tool is None:
            return current.model_copy(
                update={
                    "status": WorkflowStepStatus.FAILED,
                    "error": f"Tool '{step.tool_name}' is not registered.",
                    "updated_at": datetime.now(UTC),
                }
            )

        max_retries = min(step.max_retries, self._config.max_retries_per_step)
        retryable = step.retryable if step.retryable is not None else tool.metadata.retryable
        attempts = current.attempts
        last_error: str | None = None

        for attempt_idx in range(max_retries + 1):
            if cancel_event.is_set():
                return current.model_copy(
                    update={
                        "status": WorkflowStepStatus.CANCELLED,
                        "attempts": attempts,
                        "error": "Cancelled before step attempt.",
                        "updated_at": datetime.now(UTC),
                    }
                )

            attempts += 1
            req = ToolInvocationRequest(
                tool_name=step.tool_name,
                arguments=dict(step.arguments),
                step_id=step.step_id,
            )
            res = await self._executor.execute(
                req,
                approval_handler=approval_handler,
            )
            if res.status is ToolExecutionStatus.SUCCEEDED:
                return current.model_copy(
                    update={
                        "status": WorkflowStepStatus.SUCCEEDED,
                        "attempts": attempts,
                        "output": dict(res.output or {}),
                        "error": None,
                        "updated_at": datetime.now(UTC),
                    }
                )

            last_error = res.error or f"Tool '{step.tool_name}' returned status {res.status.value}."
            is_transient = res.status in _TRANSIENT_STATUSES or (
                retryable and res.status is ToolExecutionStatus.FAILED
            )
            if not is_transient or attempt_idx >= max_retries:
                break

            if step.retry_delay_seconds > 0:
                try:
                    await asyncio.wait_for(
                        cancel_event.wait(),
                        timeout=step.retry_delay_seconds,
                    )
                except TimeoutError:
                    logging.getLogger(__name__).debug(
                        "Workflow retry backoff elapsed without cancellation", exc_info=True
                    )

        return current.model_copy(
            update={
                "status": WorkflowStepStatus.FAILED,
                "attempts": attempts,
                "error": last_error,
                "updated_at": datetime.now(UTC),
            }
        )

    def _verify_postconditions(
        self,
        definition: WorkflowDefinition,
        records: tuple[WorkflowStepRecord, ...],
        outputs: dict[str, dict[str, Any]],
    ) -> tuple[PostconditionResult, ...]:
        by_id = {r.step_id: r for r in records}
        results: list[PostconditionResult] = []

        for pc in definition.postconditions:
            if pc.kind is PostconditionKind.STEP_SUCCEEDED:
                rec = by_id.get(pc.step_id or "")
                ok = rec is not None and rec.status is WorkflowStepStatus.SUCCEEDED
                detail = (
                    f"Step '{pc.step_id}' succeeded."
                    if ok
                    else f"Step '{pc.step_id}' did not succeed."
                )
                results.append(
                    PostconditionResult(
                        check_id=pc.check_id,
                        kind=pc.kind,
                        description=pc.description,
                        passed=ok,
                        detail=detail,
                    )
                )
            elif pc.kind in (PostconditionKind.FILE_EXISTS, PostconditionKind.FILE_NON_EMPTY):
                raw_path = pc.target_path or ""
                try:
                    resolved = (
                        resolve_approved_path(
                            raw_path,
                            normalize_approved_roots(self._approved_dirs),
                            must_exist=False,
                        )
                        if self._approved_dirs
                        else Path(raw_path).resolve()
                    )
                    exists = resolved.is_file()
                    size = resolved.stat().st_size if exists else 0
                    ok = exists and (pc.kind is PostconditionKind.FILE_EXISTS or size > 0)
                    detail = (
                        f"Verified '{resolved.name}' ({size} bytes)."
                        if ok
                        else f"File check failed for '{raw_path}' (exists={exists}, size={size})."
                    )
                except Exception as exc:
                    ok = False
                    detail = f"Path verification blocked or failed: {exc}"
                results.append(
                    PostconditionResult(
                        check_id=pc.check_id,
                        kind=pc.kind,
                        description=pc.description,
                        passed=ok,
                        detail=detail,
                    )
                )
            elif pc.kind is PostconditionKind.OUTPUT_CONTAINS:
                out_obj = outputs.get(pc.step_id or "", {})
                needle = pc.expected_substring or ""
                ok = needle in str(out_obj)
                detail = (
                    f"Output of '{pc.step_id}' contains '{needle}'."
                    if ok
                    else f"Output of '{pc.step_id}' missing '{needle}'."
                )
                results.append(
                    PostconditionResult(
                        check_id=pc.check_id,
                        kind=pc.kind,
                        description=pc.description,
                        passed=ok,
                        detail=detail,
                    )
                )
        return tuple(results)

    @staticmethod
    def _build_summary(
        *,
        definition: WorkflowDefinition,
        status: WorkflowRunStatus,
        ordered_records: tuple[WorkflowStepRecord, ...],
        resumed_ids: tuple[str, ...],
        post_results: tuple[PostconditionResult, ...],
    ) -> str:
        completed = [r.step_id for r in ordered_records if r.status is WorkflowStepStatus.SUCCEEDED]
        incomplete = [
            f"{r.step_id} ({r.status.value}: {r.error or 'not completed'})"
            for r in ordered_records
            if r.status is not WorkflowStepStatus.SUCCEEDED
        ]
        passed_pc = sum(1 for p in post_results if p.passed)
        parts = [
            f"Workflow '{definition.name}' finished with status '{status.value}'.",
            f"Completed ({len(completed)}/{len(ordered_records)}): "
            f"{', '.join(completed) if completed else 'none'}.",
        ]
        if resumed_ids:
            parts.append(f"Resumed from checkpoint: {', '.join(resumed_ids)}.")
        if incomplete:
            parts.append(f"Incomplete: {'; '.join(incomplete)}.")
        if post_results:
            parts.append(f"Postconditions verified: {passed_pc}/{len(post_results)} passed.")
        return " ".join(parts)
