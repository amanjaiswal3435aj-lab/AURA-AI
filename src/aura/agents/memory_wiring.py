"""Bridge wiring AuraMemoryFacade into PlannerAgent, RetryLoopRunner, and LongRunningTaskManager."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from aura.agents.checkpoints import LongRunningTaskManager, ManagedTaskRun
from aura.agents.critic_verifier import (
    CriticVerdict,
    RetryLoopRunner,
    VerificationSpec,
)
from aura.agents.dag_planner import PlannerAgent, TaskDag
from aura.memory.facade import AuraMemoryFacade, UnifiedContextBundle


class AuraAgentMemoryBridge:
    """Connects AuraMemoryFacade context, retry hints, and run episodes to the agent engine."""

    def __init__(
        self,
        facade: AuraMemoryFacade,
        *,
        planner: PlannerAgent | None = None,
        retry_runner: RetryLoopRunner | None = None,
        task_manager: LongRunningTaskManager | None = None,
        project_name: str = "AURA AI",
    ) -> None:
        self.facade = facade
        self.planner = planner or PlannerAgent()
        self.retry_runner = retry_runner or RetryLoopRunner()
        self.task_manager = task_manager
        self.project_name = project_name

    def plan_with_memory(
        self,
        goal: str,
        *,
        reference_now: datetime | None = None,
        session_id: str = "default",
    ) -> tuple[TaskDag, UnifiedContextBundle]:
        """Build a unified memory/RAG/episode bundle and attach it to a planned TaskDag."""
        now = reference_now or datetime.now(UTC)
        bundle = self.facade.build_context(
            goal,
            project_name=self.project_name,
            reference_now=now,
        )
        dag = self.planner.decompose_goal(
            goal,
            context={
                "project_name": self.project_name,
                "memory_context": bundle.format_for_prompt(),
            },
        )
        context_text = bundle.format_for_prompt()
        citations = [hit.citation.format_citation() for hit in bundle.rag_hits]

        for node in dag.nodes.values():
            node.inputs["project_name"] = self.project_name
            if context_text:
                node.inputs["memory_context"] = context_text
            if citations:
                node.inputs["rag_citations"] = citations

        self.facade.record_turn(
            f"Planned DAG ({len(dag.nodes)} tasks) for goal: {goal}",
            now,
            role="assistant",
            session_id=session_id,
            project_name=self.project_name,
            topics=["planning", "dag"],
            extract_memories=False,
        )
        return dag, bundle

    def run_task_with_retry_and_recall(
        self,
        dag: TaskDag,
        task_id: str,
        executor: Callable[[Any, int, str], Any],
        *,
        spec: VerificationSpec | None = None,
        session_id: str = "default",
        reference_now: datetime | None = None,
    ) -> CriticVerdict:
        """Execute a single DAG task through RetryLoopRunner and log its verdict as an episode."""
        now = reference_now or datetime.now(UTC)
        node = dag.nodes[task_id]
        if "memory_context" not in node.inputs:
            bundle = self.facade.build_context(
                f"{dag.goal} {node.title}",
                project_name=self.project_name,
                reference_now=now,
            )
            node.inputs["memory_context"] = bundle.format_for_prompt()

        verdict = self.retry_runner.execute_task(dag, task_id, executor, spec=spec)
        status_label = "PASSED" if verdict.passed else "FAILED"
        self.facade.record_turn(
            f"Task {task_id} ({node.title}) {status_label}: {verdict.summary}",
            now,
            role="system",
            session_id=session_id,
            project_name=self.project_name,
            topics=["verification", "retry", task_id],
            extract_memories=False,
        )
        return verdict

    def start_and_run_managed(
        self,
        dag: TaskDag,
        executor: Callable[[Any, int, str], object],
        *,
        run_id: str | None = None,
        max_steps: int | None = None,
        session_id: str = "default",
        reference_now: datetime | None = None,
    ) -> ManagedTaskRun:
        """Run a checkpointed DAG via LongRunningTaskManager and record lifecycle episodes."""
        if self.task_manager is None:
            raise RuntimeError("LongRunningTaskManager is not configured on this bridge.")

        now = reference_now or datetime.now(UTC)
        managed = self.task_manager.start_run(
            dag,
            run_id=run_id,
            metadata={"project_name": self.project_name, "session_id": session_id},
        )
        result = self.task_manager.run_until_pause_or_done(
            managed.run_id,
            executor,
            max_steps=max_steps,
        )
        self.facade.record_turn(
            f"Run {result.run_id} ended with status {result.status.value} "
            f"after {result.step_count} steps for goal: {dag.goal}",
            now,
            role="system",
            session_id=session_id,
            project_name=self.project_name,
            topics=["checkpoint", "run_lifecycle", result.run_id],
            extract_memories=False,
        )
        return result
