"""Unit tests for Slice 2.4: SQLite/SQLAlchemy checkpointing and pause/resume."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from aura.agents.checkpoints import (
    CheckpointStore,
    LongRunningTaskManager,
    RunStatus,
)
from aura.agents.dag_planner import DagTaskNode, SubAgentRole, TaskDag, TaskNodeStatus


def _build_three_step_dag() -> TaskDag:
    n1 = DagTaskNode("s1", "Step 1", "Gather context", SubAgentRole.RESEARCH)
    n2 = DagTaskNode("s2", "Step 2", "Implement feature", SubAgentRole.CODING, depends_on=["s1"])
    n3 = DagTaskNode(
        "s3", "Step 3", "Draft summary", SubAgentRole.COMMUNICATIONS, depends_on=["s2"]
    )
    return TaskDag("Multi-step pipeline", [n1, n2, n3], dag_id="dag-slice-24")


def test_pause_resume_and_persist_across_store_restart(tmp_path: Path) -> None:
    db_file = tmp_path / "aura_checkpoints.sqlite"
    store1 = CheckpointStore(db_file)
    manager1 = LongRunningTaskManager(store1)

    dag = _build_three_step_dag()
    manager1.start_run(dag, run_id="run-001", metadata={"owner": "Aman"})

    # Execute 1 step then pause
    executed: list[str] = []
    manager1.run_until_pause_or_done(
        "run-001",
        lambda node, _att, _fb: executed.append(node.task_id) or f"done-{node.task_id}",
        max_steps=1,
    )
    assert executed == ["s1"]
    mid_info = manager1.inspect_run("run-001")
    assert mid_info is not None
    assert mid_info.status == RunStatus.PAUSED
    assert mid_info.completed_tasks == 1
    assert mid_info.step_count == 1

    # Simulate app restart with a fresh CheckpointStore & LongRunningTaskManager
    store1.close()
    store2 = CheckpointStore(db_file)
    manager2 = LongRunningTaskManager(store2)

    restored_summary = manager2.inspect_run("run-001")
    assert restored_summary is not None
    assert restored_summary.status == RunStatus.PAUSED
    assert restored_summary.metadata["owner"] == "Aman"

    manager2.resume_run("run-001")
    finished = manager2.run_until_pause_or_done(
        "run-001",
        lambda node, _att, _fb: executed.append(node.task_id) or f"done-{node.task_id}",
    )
    assert executed == ["s1", "s2", "s3"]
    assert finished.status == RunStatus.COMPLETED
    assert all(n.status == TaskNodeStatus.COMPLETED for n in finished.dag.nodes.values())
    assert len(store2.list_checkpoints()) == 1
    store2.close()


def test_background_thread_pause_and_resume(tmp_path: Path) -> None:
    db_file = tmp_path / "bg_checkpoints.sqlite"
    store = CheckpointStore(db_file)
    manager = LongRunningTaskManager(store)
    dag = _build_three_step_dag()
    manager.start_run(dag, run_id="run-bg-1")

    started_s2 = threading.Event()

    def _slow_executor(node: DagTaskNode, _att: int, _fb: str) -> str:
        if node.task_id == "s2":
            started_s2.set()
            time.sleep(0.08)
        return f"result-{node.task_id}"

    thread = manager.run_in_background("run-bg-1", _slow_executor)
    assert started_s2.wait(timeout=2.0)
    manager.pause_run("run-bg-1")
    thread.join(timeout=2.0)

    info = manager.inspect_run("run-bg-1")
    assert info is not None
    assert info.status == RunStatus.PAUSED

    manager.resume_run("run-bg-1")
    done = manager.run_until_pause_or_done("run-bg-1", _slow_executor)
    assert done.status == RunStatus.COMPLETED
    assert done.dag.nodes["s3"].output == "result-s3"
    store.close()
