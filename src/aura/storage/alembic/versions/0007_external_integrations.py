"""Create external integration connection metadata and audit history tables."""

import sqlalchemy as sa
from alembic import op

revision: str = "0007_external_integrations"
down_revision: str | None = "0006_proactive_assistant"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Create external integration metadata and audit tables (never stores raw tokens)."""
    op.create_table(
        "integration_connections",
        sa.Column("provider_id", sa.String(length=64), nullable=False),
        sa.Column("account_label", sa.String(length=200), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("granted_scopes_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("token_id", sa.String(length=128), nullable=True),
        sa.Column("connected_at", sa.String(length=64), nullable=True),
        sa.Column("revoked_at", sa.String(length=64), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("provider_id"),
    )

    op.create_table(
        "integration_audit_entries",
        sa.Column("id", sa.String(length=128), nullable=False),
        sa.Column("provider_id", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=True),
        sa.Column("operation_name", sa.String(length=128), nullable=False),
        sa.Column("outcome", sa.String(length=64), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False, server_default=""),
        sa.Column("timestamp", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_integration_audit_timestamp",
        "integration_audit_entries",
        ["timestamp"],
    )
    op.create_index(
        "ix_integration_audit_provider",
        "integration_audit_entries",
        ["provider_id", "timestamp"],
    )


def downgrade() -> None:
    """Drop external integration metadata and audit tables."""
    op.drop_index("ix_integration_audit_provider", table_name="integration_audit_entries")
    op.drop_index("ix_integration_audit_timestamp", table_name="integration_audit_entries")
    op.drop_table("integration_audit_entries")
    op.drop_table("integration_connections")
