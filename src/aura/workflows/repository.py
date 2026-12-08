"""SQLite persistence for workflow runs, step states, and verified checkpoints."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

from aura.storage.database import DatabaseManager
from aura.workflows.contracts import (
    WorkflowCheckpoint,
    WorkflowDefinition,
    WorkflowFailurePolicy,
    WorkflowRunRecord,
    WorkflowRunStatus,
    WorkflowStepRecord,
    WorkflowStepStatus,
)
from aura.workflows.exceptions import WorkflowCheckpointError, WorkflowNotFoundError


def compute_checkpoint_digest(
    *,
    run_id: str,
    step_id: str,
    completed_step_ids: tuple[str, ...],
    outputs_snapshot: dict[str, dict[str, Any]],
) -> str:
    """Compute a deterministic SHA-256 digest over checkpoint state for integrity checks."""
    payload = {
        "run_id": run_id,
        "step_id": step_id,
        "completed_step_ids": list(completed_step_ids),
        "outputs_snapshot": outputs_snapshot,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class WorkflowRepository:
    """Transactional SQLite repository for Phase 12 workflow states and checkpoints."""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    async def create_run(
        self,
        run: WorkflowRunRecord,
        initial_steps: tuple[WorkflowStepRecord, ...],
    ) -> None:
        """Persist a new workflow run and its initial step rows atomically."""
        with self._db.session_scope() as session:
            session.execute(
                text(
                    "INSERT INTO workflow_runs ("
                    "id, workflow_id, workflow_name, title, status, plan_approved, "
                    "failure_policy, definition_json, parameters_json, summary_text, error, "
                    "created_at, updated_at, completed_at"
                    ") VALUES ("
                    ":id, :workflow_id, :workflow_name, :title, :status, :plan_approved, "
                    ":failure_policy, :definition_json, :parameters_json, :summary_text, :error, "
                    ":created_at, :updated_at, :completed_at"
                    ")"
                ),
                {
                    "id": run.run_id,
                    "workflow_id": run.workflow_id,
                    "workflow_name": run.workflow_name,
                    "title": run.title,
                    "status": run.status.value,
                    "plan_approved": 1 if run.plan_approved else 0,
                    "failure_policy": run.failure_policy.value,
                    "definition_json": run.definition.model_dump_json(),
                    "parameters_json": json.dumps(run.parameters, ensure_ascii=False),
                    "summary_text": run.summary_text,
                    "error": run.error,
                    "created_at": run.created_at.isoformat(),
                    "updated_at": run.updated_at.isoformat(),
                    "completed_at": run.completed_at.isoformat() if run.completed_at else None,
                },
            )
            for step in initial_steps:
                session.execute(
                    text(
                        "INSERT INTO workflow_step_states ("
                        "run_id, step_id, step_order, tool_name, status, attempts, "
                        "idempotent, side_effects, arguments_json, output_json, error, "
                        "checkpoint_id, updated_at"
                        ") VALUES ("
                        ":run_id, :step_id, :step_order, :tool_name, :status, :attempts, "
                        ":idempotent, :side_effects, :arguments_json, :output_json, :error, "
                        ":checkpoint_id, :updated_at"
                        ")"
                    ),
                    {
                        "run_id": step.run_id,
                        "step_id": step.step_id,
                        "step_order": step.step_order,
                        "tool_name": step.tool_name,
                        "status": step.status.value,
                        "attempts": step.attempts,
                        "idempotent": 1 if step.idempotent else 0,
                        "side_effects": 1 if step.side_effects else 0,
                        "arguments_json": json.dumps(step.arguments, ensure_ascii=False),
                        "output_json": (
                            json.dumps(step.output, ensure_ascii=False)
                            if step.output is not None
                            else None
                        ),
                        "error": step.error,
                        "checkpoint_id": step.checkpoint_id,
                        "updated_at": step.updated_at.isoformat(),
                    },
                )

    async def update_run_status(
        self,
        run_id: str,
        *,
        status: WorkflowRunStatus,
        plan_approved: bool | None = None,
        summary_text: str | None = None,
        error: str | None = None,
        completed: bool = False,
    ) -> None:
        """Update run status, approval state, and completion summary."""
        now = datetime.now(UTC).isoformat()
        with self._db.session_scope() as session:
            row = session.execute(
                text("SELECT plan_approved, summary_text FROM workflow_runs WHERE id = :id"),
                {"id": run_id},
            ).first()
            if row is None:
                raise WorkflowNotFoundError(f"Workflow run '{run_id}' not found.")
            approved_val = (
                (1 if plan_approved else 0) if plan_approved is not None else int(row.plan_approved)
            )
            summary_val = summary_text if summary_text is not None else str(row.summary_text or "")
            session.execute(
                text(
                    "UPDATE workflow_runs SET "
                    "status = :status, plan_approved = :plan_approved, "
                    "summary_text = :summary_text, error = :error, "
                    "updated_at = :updated_at, "
                    "completed_at = CASE WHEN :completed = 1 "
                    "THEN :updated_at ELSE completed_at END "
                    "WHERE id = :id"
                ),
                {
                    "id": run_id,
                    "status": status.value,
                    "plan_approved": approved_val,
                    "summary_text": summary_val,
                    "error": error,
                    "updated_at": now,
                    "completed": 1 if completed else 0,
                },
            )

    async def save_step_and_checkpoint(
        self,
        step: WorkflowStepRecord,
        checkpoint: WorkflowCheckpoint | None = None,
    ) -> None:
        """Atomically persist step state and optional verified checkpoint."""
        with self._db.session_scope() as session:
            session.execute(
                text(
                    "UPDATE workflow_step_states SET "
                    "status = :status, attempts = :attempts, idempotent = :idempotent, "
                    "side_effects = :side_effects, output_json = :output_json, "
                    "error = :error, checkpoint_id = :checkpoint_id, updated_at = :updated_at "
                    "WHERE run_id = :run_id AND step_id = :step_id"
                ),
                {
                    "run_id": step.run_id,
                    "step_id": step.step_id,
                    "status": step.status.value,
                    "attempts": step.attempts,
                    "idempotent": 1 if step.idempotent else 0,
                    "side_effects": 1 if step.side_effects else 0,
                    "output_json": (
                        json.dumps(step.output, ensure_ascii=False)
                        if step.output is not None
                        else None
                    ),
                    "error": step.error,
                    "checkpoint_id": step.checkpoint_id,
                    "updated_at": step.updated_at.isoformat(),
                },
            )
            if checkpoint is not None:
                session.execute(
                    text(
                        "INSERT INTO workflow_checkpoints ("
                        "id, run_id, step_id, step_order, state_digest, "
                        "completed_step_ids_json, outputs_snapshot_json, "
                        "safe_to_resume, notes, created_at"
                        ") VALUES ("
                        ":id, :run_id, :step_id, :step_order, :state_digest, "
                        ":completed_step_ids_json, :outputs_snapshot_json, "
                        ":safe_to_resume, :notes, :created_at"
                        ")"
                    ),
                    {
                        "id": checkpoint.checkpoint_id,
                        "run_id": checkpoint.run_id,
                        "step_id": checkpoint.step_id,
                        "step_order": checkpoint.step_order,
                        "state_digest": checkpoint.state_digest,
                        "completed_step_ids_json": json.dumps(
                            list(checkpoint.completed_step_ids), ensure_ascii=False
                        ),
                        "outputs_snapshot_json": json.dumps(
                            checkpoint.outputs_snapshot, ensure_ascii=False
                        ),
                        "safe_to_resume": 1 if checkpoint.safe_to_resume else 0,
                        "notes": checkpoint.notes,
                        "created_at": checkpoint.created_at.isoformat(),
                    },
                )

    async def get_run(self, run_id: str) -> WorkflowRunRecord:
        """Load one persisted workflow run by ID."""
        with self._db.session_scope() as session:
            row = session.execute(
                text("SELECT * FROM workflow_runs WHERE id = :id"),
                {"id": run_id},
            ).first()
            if row is None:
                raise WorkflowNotFoundError(f"Workflow run '{run_id}' not found.")
            return WorkflowRunRecord(
                run_id=str(row.id),
                workflow_id=str(row.workflow_id),
                workflow_name=str(row.workflow_name),
                title=str(row.title),
                status=WorkflowRunStatus(str(row.status)),
                plan_approved=bool(row.plan_approved),
                failure_policy=WorkflowFailurePolicy(str(row.failure_policy)),
                definition=WorkflowDefinition.model_validate_json(str(row.definition_json)),
                parameters=json.loads(str(row.parameters_json or "{}")),
                summary_text=str(row.summary_text or ""),
                error=str(row.error) if row.error is not None else None,
                created_at=_parse_dt(str(row.created_at)) or datetime.now(UTC),
                updated_at=_parse_dt(str(row.updated_at)) or datetime.now(UTC),
                completed_at=_parse_dt(str(row.completed_at)) if row.completed_at else None,
            )

    async def list_runs(self, *, limit: int = 50) -> tuple[WorkflowRunRecord, ...]:
        """Return recent persisted workflow runs newest first."""
        with self._db.session_scope() as session:
            rows = session.execute(
                text("SELECT * FROM workflow_runs ORDER BY updated_at DESC LIMIT :limit"),
                {"limit": max(1, min(500, limit))},
            ).all()
            out: list[WorkflowRunRecord] = []
            for row in rows:
                out.append(
                    WorkflowRunRecord(
                        run_id=str(row.id),
                        workflow_id=str(row.workflow_id),
                        workflow_name=str(row.workflow_name),
                        title=str(row.title),
                        status=WorkflowRunStatus(str(row.status)),
                        plan_approved=bool(row.plan_approved),
                        failure_policy=WorkflowFailurePolicy(str(row.failure_policy)),
                        definition=WorkflowDefinition.model_validate_json(str(row.definition_json)),
                        parameters=json.loads(str(row.parameters_json or "{}")),
                        summary_text=str(row.summary_text or ""),
                        error=str(row.error) if row.error is not None else None,
                        created_at=_parse_dt(str(row.created_at)) or datetime.now(UTC),
                        updated_at=_parse_dt(str(row.updated_at)) or datetime.now(UTC),
                        completed_at=(
                            _parse_dt(str(row.completed_at)) if row.completed_at else None
                        ),
                    )
                )
            return tuple(out)

    async def list_steps(self, run_id: str) -> tuple[WorkflowStepRecord, ...]:
        """Load ordered step records for one workflow run."""
        with self._db.session_scope() as session:
            rows = session.execute(
                text(
                    "SELECT * FROM workflow_step_states "
                    "WHERE run_id = :run_id ORDER BY step_order ASC"
                ),
                {"run_id": run_id},
            ).all()
            return tuple(
                WorkflowStepRecord(
                    run_id=str(r.run_id),
                    step_id=str(r.step_id),
                    step_order=int(r.step_order),
                    tool_name=str(r.tool_name),
                    status=WorkflowStepStatus(str(r.status)),
                    attempts=int(r.attempts),
                    idempotent=bool(r.idempotent),
                    side_effects=bool(r.side_effects),
                    arguments=json.loads(str(r.arguments_json or "{}")),
                    output=json.loads(str(r.output_json)) if r.output_json else None,
                    error=str(r.error) if r.error is not None else None,
                    checkpoint_id=str(r.checkpoint_id) if r.checkpoint_id else None,
                    updated_at=_parse_dt(str(r.updated_at)) or datetime.now(UTC),
                )
                for r in rows
            )

    async def get_latest_checkpoint(self, run_id: str) -> WorkflowCheckpoint | None:
        """Load and verify the latest checkpoint for run_id."""
        with self._db.session_scope() as session:
            row = session.execute(
                text(
                    "SELECT * FROM workflow_checkpoints "
                    "WHERE run_id = :run_id ORDER BY step_order DESC, created_at DESC LIMIT 1"
                ),
                {"run_id": run_id},
            ).first()
            if row is None:
                return None
            completed_ids = tuple(
                str(x) for x in json.loads(str(row.completed_step_ids_json or "[]"))
            )
            outputs_snap = json.loads(str(row.outputs_snapshot_json or "{}"))
            expected_digest = compute_checkpoint_digest(
                run_id=str(row.run_id),
                step_id=str(row.step_id),
                completed_step_ids=completed_ids,
                outputs_snapshot=outputs_snap,
            )
            if expected_digest != str(row.state_digest):
                raise WorkflowCheckpointError(
                    f"Checkpoint '{row.id}' failed integrity digest verification."
                )
            return WorkflowCheckpoint(
                checkpoint_id=str(row.id),
                run_id=str(row.run_id),
                step_id=str(row.step_id),
                step_order=int(row.step_order),
                state_digest=str(row.state_digest),
                completed_step_ids=completed_ids,
                outputs_snapshot=outputs_snap,
                safe_to_resume=bool(row.safe_to_resume),
                notes=str(row.notes or ""),
                created_at=_parse_dt(str(row.created_at)) or datetime.now(UTC),
            )
