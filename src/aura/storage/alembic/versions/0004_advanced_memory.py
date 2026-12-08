"""Create Phase 10 advanced memory items table, indexes, and FTS5 index."""

import sqlalchemy as sa
from alembic import op

revision: str = "0004_advanced_memory"
down_revision: str | None = "0003_knowledge_index"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Create memory_items table, lookup indexes, and FTS5 virtual table."""
    op.create_table(
        "memory_items",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("category", sa.String(length=32), nullable=False),
        sa.Column("title", sa.String(length=240), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("normalized_fingerprint", sa.String(length=128), nullable=False),
        sa.Column("origin", sa.String(length=32), nullable=False),
        sa.Column("approval_status", sa.String(length=32), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False, server_default="1.0"),
        sa.Column("uncertainty_note", sa.Text(), nullable=True),
        sa.Column("importance", sa.Float(), nullable=False, server_default="0.5"),
        sa.Column("source_type", sa.String(length=64), nullable=False),
        sa.Column("source_id", sa.String(length=128), nullable=True),
        sa.Column("provenance_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("tags_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("session_id", sa.String(length=64), nullable=True),
        sa.Column("project_key", sa.String(length=128), nullable=True),
        sa.Column("access_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_accessed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reviewed_by", sa.String(length=64), nullable=True),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_memory_items_category", "memory_items", ["category"])
    op.create_index("ix_memory_items_approval_status", "memory_items", ["approval_status"])
    op.create_index("ix_memory_items_fingerprint", "memory_items", ["normalized_fingerprint"])
    op.create_index("ix_memory_items_expires_at", "memory_items", ["expires_at"])
    op.create_index("ix_memory_items_project_key", "memory_items", ["project_key"])
    op.create_index("ix_memory_items_updated_at", "memory_items", ["updated_at"])

    op.execute(
        sa.text(
            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_items_fts USING fts5("
            "memory_id UNINDEXED, "
            "category UNINDEXED, "
            "title, "
            "content, "
            "summary, "
            "tags, "
            "tokenize='porter unicode61'"
            ")"
        )
    )


def downgrade() -> None:
    """Drop memory_items FTS5 table, indexes, and table cleanly."""
    op.execute(sa.text("DROP TABLE IF EXISTS memory_items_fts"))
    op.drop_index("ix_memory_items_updated_at", table_name="memory_items")
    op.drop_index("ix_memory_items_project_key", table_name="memory_items")
    op.drop_index("ix_memory_items_expires_at", table_name="memory_items")
    op.drop_index("ix_memory_items_fingerprint", table_name="memory_items")
    op.drop_index("ix_memory_items_approval_status", table_name="memory_items")
    op.drop_index("ix_memory_items_category", table_name="memory_items")
    op.drop_table("memory_items")
