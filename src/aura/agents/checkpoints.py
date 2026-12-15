"""SQLite/SQLAlchemy checkpointing and pause/resume controller for long-running DAG tasks."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from aura.agents.critic_verifier import (
    CriticVerdict,
    CriticVerifierAgent,
    RetryLoopRunner,
    RetryPolicy,
    VerificationSpec,
)
from aura.agents.dag_planner import DagTaskNode, TaskDag, TaskNodeStatus

try:
    from sqlalchemy import Column, DateTime, Integer, String, Text, create_engine, func, select
    from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

    _HAS_SQLALCHEMY = True
except ImportError:  # pragma: no cover - fallback when sqlalchemy is not installed
    _HAS_SQLALCHEMY = False


class RunStatus(StrEnum):
    """Lifecycle status for a long-running background DAG execution."""

    PENDING = "pending"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class CheckpointSummary:
    """Compact inspection summary for a persisted DAG run checkpoint."""

    run_id: str
    dag_id: str
    goal: str
    status: RunStatus
    step_count: int
    completed_tasks: int
    total_tasks: int
    updated_at: str
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class RestoredCheckpoint:
    """Full checkpoint state restored from SQLite storage."""

    run_id: str
    dag: TaskDag
    status: RunStatus
    step_count: int
    attempt_counts: dict[str, int]
    metadata: dict[str, Any]
    updated_at: str


if _HAS_SQLALCHEMY:

    class _CheckpointBase(DeclarativeBase):
        pass

    class _TaskCheckpointRow(_CheckpointBase):  # type: ignore[misc,valid-type]
        __tablename__ = "agent_task_checkpoints"

        run_id = Column(String(64), primary_key=True)
        dag_id = Column(String(64), nullable=False, index=True)
        goal = Column(Text, nullable=False)
        status = Column(String(32), nullable=False, index=True)
        step_count = Column(Integer, nullable=False, default=0)
        dag_json = Column(Text, nullable=False)
        attempts_json = Column(Text, nullable=False, default="{}")
        metadata_json = Column(Text, nullable=False, default="{}")
        updated_at = Column(
            DateTime(timezone=True),
            server_default=func.now(),
            onupdate=func.now(),
            nullable=False,
        )


class CheckpointStore:
    """SQLite/SQLAlchemy-backed persistence store for long-running DAG task checkpoints."""

    def __init__(self, db_path: Path | str = ":memory:") -> None:
        self._db_path_str = str(db_path)
        self._path: Path | None = None if self._db_path_str == ":memory:" else Path(db_path)
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._url = f"sqlite:///{self._path.as_posix()}"
        else:
            self._url = "sqlite:///:memory:"

        self._lock = threading.RLock()
        if _HAS_SQLALCHEMY:
            connect_args = {"check_same_thread": False}
            self._engine = create_engine(self._url, connect_args=connect_args, future=True)
            _CheckpointBase.metadata.create_all(self._engine)
            self._session_factory = sessionmaker(
                bind=self._engine,
                expire_on_commit=False,
                future=True,
            )
            self._conn: sqlite3.Connection | None = None
        else:  # pragma: no cover
            self._engine = None
            self._session_factory = None
            target = ":memory:" if self._path is None else str(self._path)
            self._conn = sqlite3.connect(target, check_same_thread=False)
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_task_checkpoints (
                    run_id TEXT PRIMARY KEY,
                    dag_id TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    status TEXT NOT NULL,
                    step_count INTEGER NOT NULL DEFAULT 0,
                    dag_json TEXT NOT NULL,
                    attempts_json TEXT NOT NULL DEFAULT '{}',
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
            self._conn.commit()

    @property
    def db_url(self) -> str:
        return self._url

    def save_checkpoint(
        self,
        run_id: str,
        dag: TaskDag,
        *,
        status: RunStatus = RunStatus.RUNNING,
        step_count: int = 0,
        attempt_counts: Mapping[str, int] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> CheckpointSummary:
        """Persist a DAG execution checkpoint and return its summary."""
        dag_payload = json.dumps(dag.to_dict(), ensure_ascii=False)
        attempts_payload = json.dumps(dict(attempt_counts) if attempt_counts else {})
        meta_payload = json.dumps(dict(metadata) if metadata else {}, default=str)
        completed = sum(1 for n in dag.nodes.values() if n.status == TaskNodeStatus.COMPLETED)
        total = len(dag.nodes)
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

        with self._lock:
            if _HAS_SQLALCHEMY and self._session_factory is not None:
                with Session(self._engine) as session:  # type: ignore[arg-type]
                    existing = session.get(_TaskCheckpointRow, run_id)
                    if existing is None:
                        row = _TaskCheckpointRow(
                            run_id=run_id,
                            dag_id=dag.dag_id,
                            goal=dag.goal,
                            status=status.value,
                            step_count=step_count,
                            dag_json=dag_payload,
                            attempts_json=attempts_payload,
                            metadata_json=meta_payload,
                        )
                        session.add(row)
                    else:
                        existing.dag_id = dag.dag_id
                        existing.goal = dag.goal
                        existing.status = status.value
                        existing.step_count = step_count
                        existing.dag_json = dag_payload
                        existing.attempts_json = attempts_payload
                        existing.metadata_json = meta_payload
                    session.commit()
            else:  # pragma: no cover
                if self._conn is None:
                    raise RuntimeError("SQLite connection is closed.")
                self._conn.execute(
                    """
                    INSERT INTO agent_task_checkpoints (
                        run_id, dag_id, goal, status, step_count,
                        dag_json, attempts_json, metadata_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(run_id) DO UPDATE SET
                        dag_id=excluded.dag_id,
                        goal=excluded.goal,
                        status=excluded.status,
                        step_count=excluded.step_count,
                        dag_json=excluded.dag_json,
                        attempts_json=excluded.attempts_json,
                        metadata_json=excluded.metadata_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        run_id,
                        dag.dag_id,
                        dag.goal,
                        status.value,
                        step_count,
                        dag_payload,
                        attempts_payload,
                        meta_payload,
                        stamp,
                    ),
                )
                self._conn.commit()

        return CheckpointSummary(
            run_id=run_id,
            dag_id=dag.dag_id,
            goal=dag.goal,
            status=status,
            step_count=step_count,
            completed_tasks=completed,
            total_tasks=total,
            updated_at=stamp,
            metadata=dict(metadata) if metadata else {},
        )

    def load_checkpoint(self, run_id: str) -> RestoredCheckpoint | None:
        """Load a full checkpoint and reconstruct its TaskDag."""
        with self._lock:
            if _HAS_SQLALCHEMY and self._engine is not None:
                with Session(self._engine) as session:
                    row = session.get(_TaskCheckpointRow, run_id)
                    if row is None:
                        return None
                    dag_raw = json.loads(row.dag_json)
                    attempts_raw = json.loads(row.attempts_json or "{}")
                    meta_raw = json.loads(row.metadata_json or "{}")
                    updated_str = (
                        row.updated_at.isoformat()
                        if hasattr(row.updated_at, "isoformat")
                        else str(row.updated_at)
                    )
                    return RestoredCheckpoint(
                        run_id=str(row.run_id),
                        dag=TaskDag.from_dict(dag_raw),
                        status=RunStatus(str(row.status)),
                        step_count=int(row.step_count),
                        attempt_counts={str(k): int(v) for k, v in attempts_raw.items()},
                        metadata=dict(meta_raw) if isinstance(meta_raw, dict) else {},
                        updated_at=updated_str,
                    )
            if self._conn is None:  # pragma: no cover
                raise RuntimeError("SQLite connection is closed.")
            cur = self._conn.execute(
                """
                SELECT run_id, status, step_count, dag_json,
                       attempts_json, metadata_json, updated_at
                FROM agent_task_checkpoints WHERE run_id = ?
                """,
                (run_id,),
            )
            record = cur.fetchone()
            if record is None:
                return None
            _, status_s, step_cnt, dag_s, att_s, meta_s, upd_s = record
            return RestoredCheckpoint(
                run_id=str(run_id),
                dag=TaskDag.from_dict(json.loads(dag_s)),
                status=RunStatus(str(status_s)),
                step_count=int(step_cnt),
                attempt_counts={str(k): int(v) for k, v in json.loads(att_s or "{}").items()},
                metadata=dict(json.loads(meta_s or "{}")),
                updated_at=str(upd_s),
            )

    def list_checkpoints(self) -> list[CheckpointSummary]:
        """Return summaries of all persisted checkpoints."""
        summaries: list[CheckpointSummary] = []
        with self._lock:
            if _HAS_SQLALCHEMY and self._engine is not None:
                with Session(self._engine) as session:
                    stmt = select(_TaskCheckpointRow).order_by(_TaskCheckpointRow.run_id)
                    rows = session.scalars(stmt).all()
                    for row in rows:
                        dag_obj = TaskDag.from_dict(json.loads(row.dag_json))
                        completed = sum(
                            1
                            for n in dag_obj.nodes.values()
                            if n.status == TaskNodeStatus.COMPLETED
                        )
                        meta_raw = json.loads(row.metadata_json or "{}")
                        updated_str = (
                            row.updated_at.isoformat()
                            if hasattr(row.updated_at, "isoformat")
                            else str(row.updated_at)
                        )
                        summaries.append(
                            CheckpointSummary(
                                run_id=str(row.run_id),
                                dag_id=str(row.dag_id),
                                goal=str(row.goal),
                                status=RunStatus(str(row.status)),
                                step_count=int(row.step_count),
                                completed_tasks=completed,
                                total_tasks=len(dag_obj.nodes),
                                updated_at=updated_str,
                                metadata=dict(meta_raw) if isinstance(meta_raw, dict) else {},
                            )
                        )
                return summaries

            if self._conn is None:  # pragma: no cover
                raise RuntimeError("SQLite connection is closed.")
            cur = self._conn.execute(
                """
                SELECT run_id, dag_id, goal, status, step_count, dag_json, metadata_json, updated_at
                FROM agent_task_checkpoints ORDER BY run_id
                """
            )
            for run_id, dag_id, goal, status_s, step_cnt, dag_s, meta_s, upd_s in cur.fetchall():
                dag_obj = TaskDag.from_dict(json.loads(dag_s))
                completed = sum(
                    1 for n in dag_obj.nodes.values() if n.status == TaskNodeStatus.COMPLETED
                )
                summaries.append(
                    CheckpointSummary(
                        run_id=str(run_id),
                        dag_id=str(dag_id),
                        goal=str(goal),
                        status=RunStatus(str(status_s)),
                        step_count=int(step_cnt),
                        completed_tasks=completed,
                        total_tasks=len(dag_obj.nodes),
                        updated_at=str(upd_s),
                        metadata=dict(json.loads(meta_s or "{}")),
                    )
                )
            return summaries

    def delete_checkpoint(self, run_id: str) -> bool:
        """Delete a persisted checkpoint by run_id."""
        with self._lock:
            if _HAS_SQLALCHEMY and self._engine is not None:
                with Session(self._engine) as session:
                    row = session.get(_TaskCheckpointRow, run_id)
                    if row is None:
                        return False
                    session.delete(row)
                    session.commit()
                    return True
            if self._conn is None:  # pragma: no cover
                raise RuntimeError("SQLite connection is closed.")
            cur = self._conn.execute(
                "DELETE FROM agent_task_checkpoints WHERE run_id = ?",
                (run_id,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def close(self) -> None:
        """Dispose database engine/connection resources cleanly."""
        with self._lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None
            if self._conn is not None:  # pragma: no cover
                self._conn.close()
                self._conn = None


@dataclass(slots=True)
class ManagedTaskRun:
    """In-memory handle for a checkpointed or background DAG execution run."""

    run_id: str
    dag: TaskDag
    status: RunStatus = RunStatus.PENDING
    step_count: int = 0
    attempt_counts: dict[str, int] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    verdicts: dict[str, CriticVerdict] = field(default_factory=dict)
    pause_requested: bool = False


StepExecutorFn = Callable[[DagTaskNode, int, str], object]


class LongRunningTaskManager:
    """Executes, pauses, resumes, and inspects long-running DAG tasks with SQLite checkpoints."""

    def __init__(
        self,
        store: CheckpointStore,
        *,
        retry_runner: RetryLoopRunner | None = None,
    ) -> None:
        self._store = store
        self._retry_runner = retry_runner or RetryLoopRunner(
            critic=CriticVerifierAgent(),
            policy=RetryPolicy(max_retries=2),
        )
        self._runs: dict[str, ManagedTaskRun] = {}
        self._lock = threading.RLock()

    @property
    def store(self) -> CheckpointStore:
        return self._store

    def start_run(
        self,
        dag: TaskDag,
        *,
        run_id: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ManagedTaskRun:
        """Register and checkpoint a new DAG run."""
        rid = run_id or f"run-{uuid.uuid4().hex[:10]}"
        meta = dict(metadata) if metadata else {}
        managed = ManagedTaskRun(
            run_id=rid,
            dag=dag,
            status=RunStatus.PENDING,
            step_count=0,
            metadata=meta,
        )
        with self._lock:
            self._runs[rid] = managed
            self._store.save_checkpoint(
                rid,
                dag,
                status=RunStatus.PENDING,
                step_count=0,
                attempt_counts=managed.attempt_counts,
                metadata=managed.metadata,
            )
        return managed

    def pause_run(self, run_id: str) -> ManagedTaskRun:
        """Mark an active or pending run as PAUSED and persist a checkpoint."""
        with self._lock:
            managed = self._get_or_load_run(run_id)
            managed.pause_requested = True
            if managed.status not in (RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED):
                managed.status = RunStatus.PAUSED
            self._store.save_checkpoint(
                managed.run_id,
                managed.dag,
                status=managed.status,
                step_count=managed.step_count,
                attempt_counts=managed.attempt_counts,
                metadata=managed.metadata,
            )
            return managed

    def resume_run(self, run_id: str) -> ManagedTaskRun:
        """Resume a paused or checkpointed run, resetting interrupted RUNNING nodes."""
        with self._lock:
            managed = self._get_or_load_run(run_id)
            for node in managed.dag.nodes.values():
                if node.status == TaskNodeStatus.RUNNING:
                    node.status = TaskNodeStatus.READY
            managed.pause_requested = False
            if managed.status != RunStatus.COMPLETED:
                managed.status = RunStatus.RUNNING
            self._store.save_checkpoint(
                managed.run_id,
                managed.dag,
                status=managed.status,
                step_count=managed.step_count,
                attempt_counts=managed.attempt_counts,
                metadata=managed.metadata,
            )
            return managed

    def inspect_run(self, run_id: str) -> CheckpointSummary | None:
        """Inspect current checkpoint summary for run_id from memory or SQLite."""
        with self._lock:
            managed = self._runs.get(run_id)
            if managed is not None:
                completed = sum(
                    1 for n in managed.dag.nodes.values() if n.status == TaskNodeStatus.COMPLETED
                )
                return CheckpointSummary(
                    run_id=managed.run_id,
                    dag_id=managed.dag.dag_id,
                    goal=managed.dag.goal,
                    status=managed.status,
                    step_count=managed.step_count,
                    completed_tasks=completed,
                    total_tasks=len(managed.dag.nodes),
                    updated_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    metadata=dict(managed.metadata),
                )
            restored = self._store.load_checkpoint(run_id)
            if restored is None:
                return None
            completed = sum(
                1 for n in restored.dag.nodes.values() if n.status == TaskNodeStatus.COMPLETED
            )
            return CheckpointSummary(
                run_id=restored.run_id,
                dag_id=restored.dag.dag_id,
                goal=restored.dag.goal,
                status=restored.status,
                step_count=restored.step_count,
                completed_tasks=completed,
                total_tasks=len(restored.dag.nodes),
                updated_at=restored.updated_at,
                metadata=dict(restored.metadata),
            )

    def run_until_pause_or_done(
        self,
        run_id: str,
        executor: StepExecutorFn,
        *,
        max_steps: int | None = None,
        specs_by_task: Mapping[str, VerificationSpec] | None = None,
    ) -> ManagedTaskRun:
        """Execute ready DAG nodes step-by-step, saving checkpoints and honoring pause."""
        specs = dict(specs_by_task) if specs_by_task else {}
        executed_this_call = 0

        with self._lock:
            managed = self._get_or_load_run(run_id)
            if managed.status == RunStatus.PAUSED:
                self.resume_run(run_id)
            managed.status = RunStatus.RUNNING
            managed.pause_requested = False

        while True:
            if max_steps is not None and executed_this_call >= max_steps:
                with self._lock:
                    managed.status = RunStatus.PAUSED
                    self._store.save_checkpoint(
                        managed.run_id,
                        managed.dag,
                        status=managed.status,
                        step_count=managed.step_count,
                        attempt_counts=managed.attempt_counts,
                        metadata=managed.metadata,
                    )
                return managed

            with self._lock:
                if managed.pause_requested or managed.status == RunStatus.PAUSED:
                    managed.status = RunStatus.PAUSED
                    self._store.save_checkpoint(
                        managed.run_id,
                        managed.dag,
                        status=managed.status,
                        step_count=managed.step_count,
                        attempt_counts=managed.attempt_counts,
                        metadata=managed.metadata,
                    )
                    return managed

                ready = managed.dag.ready_tasks()
                if not ready:
                    break
                current_node = ready[0]

            verdict = self._retry_runner.execute_task(
                managed.dag,
                current_node.task_id,
                executor,
                spec=specs.get(current_node.task_id),
            )
            executed_this_call += 1

            with self._lock:
                managed.verdicts[current_node.task_id] = verdict
                managed.step_count += 1
                managed.attempt_counts[current_node.task_id] = (
                    managed.attempt_counts.get(current_node.task_id, 0) + 1
                )
                if not verdict.passed:
                    managed.status = RunStatus.FAILED
                elif managed.dag.is_complete():
                    managed.status = RunStatus.COMPLETED
                elif managed.pause_requested:
                    managed.status = RunStatus.PAUSED

                self._store.save_checkpoint(
                    managed.run_id,
                    managed.dag,
                    status=managed.status,
                    step_count=managed.step_count,
                    attempt_counts=managed.attempt_counts,
                    metadata=managed.metadata,
                )

                if managed.status in (RunStatus.FAILED, RunStatus.PAUSED):
                    return managed

        with self._lock:
            if managed.status != RunStatus.FAILED:
                managed.status = (
                    RunStatus.COMPLETED if managed.dag.is_complete() else RunStatus.RUNNING
                )
            self._store.save_checkpoint(
                managed.run_id,
                managed.dag,
                status=managed.status,
                step_count=managed.step_count,
                attempt_counts=managed.attempt_counts,
                metadata=managed.metadata,
            )
        return managed

    def run_in_background(
        self,
        run_id: str,
        executor: StepExecutorFn,
        *,
        specs_by_task: Mapping[str, VerificationSpec] | None = None,
    ) -> threading.Thread:
        """Start execution on a daemon background thread and return the thread handle."""
        thread = threading.Thread(
            target=self.run_until_pause_or_done,
            args=(run_id, executor),
            kwargs={"specs_by_task": specs_by_task},
            name=f"aura-task-{run_id}",
            daemon=True,
        )
        thread.start()
        return thread

    def _get_or_load_run(self, run_id: str) -> ManagedTaskRun:
        existing = self._runs.get(run_id)
        if existing is not None:
            return existing
        restored = self._store.load_checkpoint(run_id)
        if restored is None:
            raise KeyError(f"Unknown task run_id: {run_id}")
        managed = ManagedTaskRun(
            run_id=restored.run_id,
            dag=restored.dag,
            status=restored.status,
            step_count=restored.step_count,
            attempt_counts=dict(restored.attempt_counts),
            metadata=dict(restored.metadata),
        )
        self._runs[run_id] = managed
        return managed
