"""Create audit_records table for deterministic tool execution auditing."""

import sqlalchemy as sa
from alembic import op

revision: str = "0002_audit_records"
down_revision: str | None = "0001_initial_conversations"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Create audit_records table and lookup indexes."""
    op.create_table(
        "audit_records",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("invocation_id", sa.String(length=36), nullable=False),
        sa.Column("conversation_id", sa.String(length=36), nullable=True),
        sa.Column("session_id", sa.String(length=36), nullable=True),
        sa.Column("task_id", sa.String(length=36), nullable=True),
        sa.Column("step_id", sa.String(length=64), nullable=True),
        sa.Column("tool_name", sa.String(length=64), nullable=False),
        sa.Column("risk_level", sa.String(length=32), nullable=False),
        sa.Column("policy_decision", sa.String(length=32), nullable=False),
        sa.Column("approval_status", sa.String(length=32), nullable=False),
        sa.Column("execution_status", sa.String(length=32), nullable=False),
        sa.Column("arguments_json", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_audit_records_created_at", "audit_records", ["created_at"])
    op.create_index("ix_audit_records_tool_name", "audit_records", ["tool_name"])
    op.create_index("ix_audit_records_task_id", "audit_records", ["task_id"])
    op.create_index(
        "ix_audit_records_conversation_id",
        "audit_records",
        ["conversation_id"],
    )


def downgrade() -> None:
    """Drop audit_records table and indexes."""
    op.drop_index("ix_audit_records_conversation_id", table_name="audit_records")
    op.drop_index("ix_audit_records_task_id", table_name="audit_records")
    op.drop_index("ix_audit_records_tool_name", table_name="audit_records")
    op.drop_index("ix_audit_records_created_at", table_name="audit_records")
    op.drop_table("audit_records")
