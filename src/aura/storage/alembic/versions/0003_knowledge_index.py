"""Create personal knowledge documents, chunks, and FTS5 tables."""

import sqlalchemy as sa
from alembic import op

revision: str = "0003_knowledge_index"
down_revision: str | None = "0002_audit_records"
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Create knowledge_documents, knowledge_chunks, lookup indexes, and FTS5 table."""
    op.create_table(
        "knowledge_documents",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("file_path", sa.Text(), nullable=False),
        sa.Column("root_path", sa.Text(), nullable=False),
        sa.Column("relative_path", sa.Text(), nullable=False),
        sa.Column("filename", sa.String(length=260), nullable=False),
        sa.Column("extension", sa.String(length=32), nullable=False),
        sa.Column("format_kind", sa.String(length=32), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("modified_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sha256", sa.String(length=128), nullable=False),
        sa.Column("title", sa.String(length=300), nullable=False),
        sa.Column("author", sa.String(length=200), nullable=True),
        sa.Column("page_count", sa.Integer(), nullable=True),
        sa.Column("sheet_names_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("line_count", sa.Integer(), nullable=True),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("extraction_method", sa.String(length=64), nullable=False),
        sa.Column("warnings_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("indexed_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("file_path", name="uq_knowledge_documents_file_path"),
    )
    op.create_index(
        "ix_knowledge_documents_root_path",
        "knowledge_documents",
        ["root_path"],
    )
    op.create_index(
        "ix_knowledge_documents_format_kind",
        "knowledge_documents",
        ["format_kind"],
    )
    op.create_index(
        "ix_knowledge_documents_indexed_at",
        "knowledge_documents",
        ["indexed_at"],
    )

    op.create_table(
        "knowledge_chunks",
        sa.Column("id", sa.String(length=80), nullable=False),
        sa.Column("document_id", sa.String(length=64), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("location_label", sa.String(length=300), nullable=False),
        sa.Column("locator_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("char_start", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("char_end", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("token_estimate", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("content_sha256", sa.String(length=128), nullable=False),
        sa.Column("embedding_model", sa.String(length=200), nullable=False),
        sa.Column("embedding_dim", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("embedding_blob", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["knowledge_documents.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("document_id", "chunk_index", name="uq_knowledge_chunks_doc_idx"),
    )
    op.create_index(
        "ix_knowledge_chunks_document_id",
        "knowledge_chunks",
        ["document_id"],
    )

    op.execute(
        sa.text(
            "CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_chunks_fts USING fts5("
            "chunk_id UNINDEXED, "
            "document_id UNINDEXED, "
            "title, "
            "location_label, "
            "content, "
            "tokenize='porter unicode61'"
            ")"
        )
    )


def downgrade() -> None:
    """Drop FTS5 virtual table, knowledge_chunks, and knowledge_documents cleanly."""
    op.execute(sa.text("DROP TABLE IF EXISTS knowledge_chunks_fts"))
    op.drop_index("ix_knowledge_chunks_document_id", table_name="knowledge_chunks")
    op.drop_table("knowledge_chunks")
    op.drop_index("ix_knowledge_documents_indexed_at", table_name="knowledge_documents")
    op.drop_index("ix_knowledge_documents_format_kind", table_name="knowledge_documents")
    op.drop_index("ix_knowledge_documents_root_path", table_name="knowledge_documents")
    op.drop_table("knowledge_documents")
