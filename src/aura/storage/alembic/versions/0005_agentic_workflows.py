"""Create Phase 12 agentic workflow runs, step states, and checkpoints tables."""

import sqlalchemy as sa
from alembic import op

revision: str = "0005_agentic_workflows"
down_revision: str | None = "0004_advanced_memory"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Create workflow_runs, workflow_step_states, and workflow_checkpoints tables."""
    op.create_table(
        "workflow_runs",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("workflow_id", sa.String(length=128), nullable=False),
        sa.Column("workflow_name", sa.String(length=200), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("plan_approved", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("failure_policy", sa.String(length=32), nullable=False),
        sa.Column("definition_json", sa.Text(), nullable=False),
        sa.Column("parameters_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("summary_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.Column("completed_at", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_workflow_runs_status_updated", "workflow_runs", ["status", "updated_at"])

    op.create_table(
        "workflow_step_states",
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("step_id", sa.String(length=64), nullable=False),
        sa.Column("step_order", sa.Integer(), nullable=False),
        sa.Column("tool_name", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("idempotent", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("side_effects", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("arguments_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("output_json", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("checkpoint_id", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("run_id", "step_id"),
        sa.ForeignKeyConstraint(["run_id"], ["workflow_runs.id"], ondelete="CASCADE"),
    )

    op.create_table(
        "workflow_checkpoints",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("run_id", sa.String(length=64), nullable=False),
        sa.Column("step_id", sa.String(length=64), nullable=False),
        sa.Column("step_order", sa.Integer(), nullable=False),
        sa.Column("state_digest", sa.String(length=128), nullable=False),
        sa.Column("completed_step_ids_json", sa.Text(), nullable=False),
        sa.Column("outputs_snapshot_json", sa.Text(), nullable=False),
        sa.Column("safe_to_resume", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("notes", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["run_id"], ["workflow_runs.id"], ondelete="CASCADE"),
    )
    op.create_index(
        "ix_workflow_checkpoints_run_order",
        "workflow_checkpoints",
        ["run_id", "step_order"],
    )


def downgrade() -> None:
    """Drop Phase 12 workflow tables."""
    op.drop_index("ix_workflow_checkpoints_run_order", table_name="workflow_checkpoints")
    op.drop_table("workflow_checkpoints")
    op.drop_table("workflow_step_states")
    op.drop_index("ix_workflow_runs_status_updated", table_name="workflow_runs")
    op.drop_table("workflow_runs")
