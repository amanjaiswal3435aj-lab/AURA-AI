"""Create Phase 15 proactive scheduler, task runs, rules, and notifications tables."""

import sqlalchemy as sa
from alembic import op

revision: str = "0006_proactive_assistant"
down_revision: str | None = "0005_agentic_workflows"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Create Phase 15 proactive assistant tables and indexes."""
    op.create_table(
        "proactive_tasks",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("task_kind", sa.String(length=48), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False, server_default="50"),
        sa.Column("schedule_json", sa.Text(), nullable=False),
        sa.Column("retry_policy_json", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column(
            "permission_scope",
            sa.String(length=48),
            nullable=False,
            server_default="read_only",
        ),
        sa.Column("requires_approval", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("approved", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("user_configured", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("notify_on_complete", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("notify_on_failure", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("next_run_at", sa.String(length=64), nullable=True),
        sa.Column("last_run_at", sa.String(length=64), nullable=True),
        sa.Column("run_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_proactive_tasks_status_next_run",
        "proactive_tasks",
        ["status", "next_run_at"],
    )

    op.create_table(
        "proactive_runs",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("scheduled_for", sa.String(length=64), nullable=False),
        sa.Column("started_at", sa.String(length=64), nullable=True),
        sa.Column("completed_at", sa.String(length=64), nullable=True),
        sa.Column("output_json", sa.Text(), nullable=True),
        sa.Column("summary_text", sa.Text(), nullable=False, server_default=""),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["task_id"], ["proactive_tasks.id"], ondelete="CASCADE"),
    )
    op.create_index(
        "ix_proactive_runs_task_created",
        "proactive_runs",
        ["task_id", "created_at"],
    )

    op.create_table(
        "proactive_rules",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("trigger_kind", sa.String(length=48), nullable=False),
        sa.Column("enabled", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("condition_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("action_kind", sa.String(length=48), nullable=False),
        sa.Column("action_config_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("cooldown_seconds", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_triggered_at", sa.String(length=64), nullable=True),
        sa.Column("trigger_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_proactive_rules_trigger_enabled",
        "proactive_rules",
        ["trigger_kind", "enabled"],
    )

    op.create_table(
        "proactive_notifications",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("task_id", sa.String(length=64), nullable=True),
        sa.Column("run_id", sa.String(length=64), nullable=True),
        sa.Column("rule_id", sa.String(length=64), nullable=True),
        sa.Column("kind", sa.String(length=48), nullable=False),
        sa.Column("severity", sa.String(length=16), nullable=False, server_default="info"),
        sa.Column("title", sa.String(length=200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="unread"),
        sa.Column("snoozed_until", sa.String(length=64), nullable=True),
        sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.ForeignKeyConstraint(["task_id"], ["proactive_tasks.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["run_id"], ["proactive_runs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["rule_id"], ["proactive_rules.id"], ondelete="SET NULL"),
    )
    op.create_index(
        "ix_proactive_notifications_status_created",
        "proactive_notifications",
        ["status", "created_at"],
    )


def downgrade() -> None:
    """Drop Phase 15 proactive tables."""
    op.drop_index("ix_proactive_notifications_status_created", table_name="proactive_notifications")
    op.drop_table("proactive_notifications")
    op.drop_index("ix_proactive_rules_trigger_enabled", table_name="proactive_rules")
    op.drop_table("proactive_rules")
    op.drop_index("ix_proactive_runs_task_created", table_name="proactive_runs")
    op.drop_table("proactive_runs")
    op.drop_index("ix_proactive_tasks_status_next_run", table_name="proactive_tasks")
    op.drop_table("proactive_tasks")
