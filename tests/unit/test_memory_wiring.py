"""Unit tests for AuraAgentMemoryBridge wiring PlannerAgent, RetryLoopRunner, and checkpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from aura.agents.checkpoints import CheckpointStore, LongRunningTaskManager, RunStatus
from aura.agents.critic_verifier import VerificationSpec
from aura.agents.dag_planner import DagTaskNode, SubAgentRole, TaskDag
from aura.agents.memory_wiring import AuraAgentMemoryBridge
from aura.memory.episodic_recall import EpisodicMemoryStore
from aura.memory.facade import AuraMemoryFacade
from aura.memory.personal_memory import PersonalMemoryStore


def test_bridge_plans_verifies_and_logs_checkpoint_episodes(tmp_path: Path) -> None:
    docs_dir = tmp_path / "notes"
    docs_dir.mkdir()
    (docs_dir / "checkpointing.md").write_text(
        "# Checkpointing\nPersist DAG snapshots to SQLite.\n",
        encoding="utf-8",
    )

    personal = PersonalMemoryStore(tmp_path / "personal.sqlite")
    episodes = EpisodicMemoryStore(tmp_path / "episodes.sqlite")
    ckpt_store = CheckpointStore(tmp_path / "checkpoints.sqlite")
    task_manager = LongRunningTaskManager(ckpt_store)
    facade = AuraMemoryFacade(personal_store=personal, episodic_store=episodes)

    try:
        facade.index_directory(docs_dir)
        tz = timezone(timedelta(hours=5, minutes=30))
        ref_now = datetime(2026, 12, 14, 23, 25, tzinfo=tz)

        facade.record_turn(
            "I prefer Python 3.12 and ruff for linting.",
            datetime(2026, 12, 8, 18, 0, tzinfo=tz),
            role="user",
            session_id="s-prev",
            project_name="AURA AI",
        )

        bridge = AuraAgentMemoryBridge(
            facade,
            task_manager=task_manager,
            project_name="AURA AI",
        )

        n1 = DagTaskNode("t1", "Check SQLite setup", "Verify checkpointing", SubAgentRole.CODING)
        n2 = DagTaskNode(
            "t2", "Summarize run", "Write summary", SubAgentRole.COMMUNICATIONS, depends_on=["t1"]
        )
        dag = TaskDag("Persist run state", [n1, n2], dag_id="dag-wired-1")

        # Attach memory context & test single-task retry verification
        planned_dag, bundle = bridge.plan_with_memory(
            "Persist run state with SQLite checkpoints",
            reference_now=ref_now,
            session_id="s-live",
        )
        assert len(bundle.rag_hits) >= 1
        first_node = next(iter(planned_dag.nodes.values()))
        assert "memory_context" in first_node.inputs

        verdict = bridge.run_task_with_retry_and_recall(
            dag,
            "t1",
            lambda _node, _att, _fb: "SQLite checkpoint snapshot verified",
            spec=VerificationSpec(required_keywords=("SQLite",)),
            session_id="s-live",
            reference_now=ref_now,
        )
        assert verdict.passed is True

        # Execute full DAG through LongRunningTaskManager and log completion episode
        run_state = bridge.start_and_run_managed(
            dag,
            lambda node, _att, _fb: f"done-{node.task_id}",
            run_id="run-wired-01",
            session_id="s-live",
            reference_now=ref_now,
        )
        assert run_state.status == RunStatus.COMPLETED

        recalled = facade.recall.recall(
            "run-wired-01 checkpoint status today",
            reference_now=ref_now,
            project_name="AURA AI",
        )
        assert any("run-wired-01" in hit.episode.content for hit in recalled)
    finally:
        ckpt_store.close()
        personal.close()
        episodes.close()
