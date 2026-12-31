"""SQLite + FTS5 persistence layer for Phase 10 Advanced Memory."""

import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa

from aura.memory.contracts import (
    MemoryApprovalStatus,
    MemoryCategory,
    MemoryOrigin,
    MemoryProvenance,
    MemoryRecord,
    MemoryStats,
)
from aura.storage.database import DatabaseManager
from aura.storage.models import UTCDateTime

_MEMORY_META = sa.MetaData()

memory_items_table = sa.Table(
    "memory_items",
    _MEMORY_META,
    sa.Column("id", sa.String(length=64), primary_key=True),
    sa.Column("category", sa.String(length=32), nullable=False),
    sa.Column("title", sa.String(length=240), nullable=False),
    sa.Column("content", sa.Text(), nullable=False),
    sa.Column("summary", sa.Text(), nullable=True),
    sa.Column("normalized_fingerprint", sa.String(length=128), nullable=False),
    sa.Column("origin", sa.String(length=32), nullable=False),
    sa.Column("approval_status", sa.String(length=32), nullable=False),
    sa.Column("confidence", sa.Float(), nullable=False),
    sa.Column("uncertainty_note", sa.Text(), nullable=True),
    sa.Column("importance", sa.Float(), nullable=False),
    sa.Column("source_type", sa.String(length=64), nullable=False),
    sa.Column("source_id", sa.String(length=128), nullable=True),
    sa.Column("provenance_json", sa.Text(), nullable=False),
    sa.Column("tags_json", sa.Text(), nullable=False),
    sa.Column("session_id", sa.String(length=64), nullable=True),
    sa.Column("project_key", sa.String(length=128), nullable=True),
    sa.Column("access_count", sa.Integer(), nullable=False),
    sa.Column("created_at", UTCDateTime(), nullable=False),
    sa.Column("updated_at", UTCDateTime(), nullable=False),
    sa.Column("last_accessed_at", UTCDateTime(), nullable=True),
    sa.Column("expires_at", UTCDateTime(), nullable=True),
    sa.Column("reviewed_at", UTCDateTime(), nullable=True),
    sa.Column("reviewed_by", sa.String(length=64), nullable=True),
)

_FTS_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")


def _build_fts_query(query: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(query.strip())
    if not tokens:
        return ""
    return " OR ".join(f'"{tok}"*' for tok in tokens[:12])


def _row_to_record(row: sa.RowMapping) -> MemoryRecord:
    raw_prov = json.loads(row["provenance_json"] or "{}")
    raw_tags = json.loads(row["tags_json"] or "[]")
    provenance = MemoryProvenance(
        source_type=str(row["source_type"]),
        source_id=row["source_id"],
        conversation_id=raw_prov.get("conversation_id"),
        session_id=raw_prov.get("session_id") or row["session_id"],
        details=dict(raw_prov.get("details") or {}),
    )
    return MemoryRecord(
        memory_id=str(row["id"]),
        category=MemoryCategory(str(row["category"])),
        title=str(row["title"]),
        content=str(row["content"]),
        summary=row["summary"],
        normalized_fingerprint=str(row["normalized_fingerprint"]),
        origin=MemoryOrigin(str(row["origin"])),
        approval_status=MemoryApprovalStatus(str(row["approval_status"])),
        confidence=float(row["confidence"]),
        uncertainty_note=row["uncertainty_note"],
        importance=float(row["importance"]),
        provenance=provenance,
        tags=tuple(str(t) for t in raw_tags),
        session_id=row["session_id"],
        project_key=row["project_key"],
        access_count=int(row["access_count"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        last_accessed_at=row["last_accessed_at"],
        expires_at=row["expires_at"],
        reviewed_at=row["reviewed_at"],
        reviewed_by=row["reviewed_by"],
    )


class MemoryStore:
    """Synchronous SQLite + FTS5 store invoked via asyncio.to_thread by MemoryService."""

    def __init__(self, database_manager: DatabaseManager) -> None:
        self._db = database_manager

    def _sync_fts(self, session, record: MemoryRecord) -> None:
        session.execute(
            sa.text("DELETE FROM memory_items_fts WHERE memory_id = :mid"),
            {"mid": record.memory_id},
        )
        session.execute(
            sa.text(
                "INSERT INTO memory_items_fts(memory_id, category, title, content, summary, tags) "
                "VALUES (:mid, :cat, :title, :content, :summary, :tags)"
            ),
            {
                "mid": record.memory_id,
                "cat": record.category.value,
                "title": record.title,
                "content": record.content,
                "summary": record.summary or "",
                "tags": " ".join(record.tags),
            },
        )

    def upsert_record(self, record: MemoryRecord) -> MemoryRecord:
        """Insert or update a memory record and synchronize its FTS5 entry atomically."""
        prov_payload = json.dumps(
            {
                "conversation_id": record.provenance.conversation_id,
                "session_id": record.provenance.session_id,
                "details": record.provenance.details,
            },
            sort_keys=True,
        )
        tags_payload = json.dumps(list(record.tags))
        values = {
            "id": record.memory_id,
            "category": record.category.value,
            "title": record.title,
            "content": record.content,
            "summary": record.summary,
            "normalized_fingerprint": record.normalized_fingerprint,
            "origin": record.origin.value,
            "approval_status": record.approval_status.value,
            "confidence": float(record.confidence),
            "uncertainty_note": record.uncertainty_note,
            "importance": float(record.importance),
            "source_type": record.provenance.source_type,
            "source_id": record.provenance.source_id,
            "provenance_json": prov_payload,
            "tags_json": tags_payload,
            "session_id": record.session_id,
            "project_key": record.project_key,
            "access_count": int(record.access_count),
            "created_at": record.created_at,
            "updated_at": record.updated_at,
            "last_accessed_at": record.last_accessed_at,
            "expires_at": record.expires_at,
            "reviewed_at": record.reviewed_at,
            "reviewed_by": record.reviewed_by,
        }
        with self._db.session_scope() as session:
            existing = session.execute(
                sa.select(memory_items_table.c.id).where(
                    memory_items_table.c.id == record.memory_id
                )
            ).first()
            if existing is None:
                session.execute(memory_items_table.insert().values(**values))
            else:
                upd_values = {k: v for k, v in values.items() if k != "id"}
                session.execute(
                    memory_items_table.update()
                    .where(memory_items_table.c.id == record.memory_id)
                    .values(**upd_values)
                )
            self._sync_fts(session, record)
        return record

    def get_by_id(self, memory_id: str) -> MemoryRecord | None:
        """Fetch a single memory record by identifier."""
        with self._db.session_scope() as session:
            row = (
                session.execute(
                    sa.select(memory_items_table).where(memory_items_table.c.id == memory_id)
                )
                .mappings()
                .first()
            )
            return _row_to_record(row) if row is not None else None

    def find_by_fingerprint(
        self,
        fingerprint: str,
        *,
        exclude_statuses: Sequence[MemoryApprovalStatus] = (
            MemoryApprovalStatus.REJECTED,
            MemoryApprovalStatus.EXPIRED,
        ),
    ) -> MemoryRecord | None:
        """Return an active memory matching an exact normalized fingerprint."""
        stmt = sa.select(memory_items_table).where(
            memory_items_table.c.normalized_fingerprint == fingerprint
        )
        if exclude_statuses:
            stmt = stmt.where(
                memory_items_table.c.approval_status.notin_([s.value for s in exclude_statuses])
            )
        stmt = stmt.order_by(memory_items_table.c.updated_at.desc()).limit(1)
        with self._db.session_scope() as session:
            row = session.execute(stmt).mappings().first()
            return _row_to_record(row) if row is not None else None

    def list_records(
        self,
        *,
        categories: Sequence[MemoryCategory] | None = None,
        statuses: Sequence[MemoryApprovalStatus] | None = None,
        project_key: str | None = None,
        session_id: str | None = None,
        limit: int = 200,
    ) -> tuple[MemoryRecord, ...]:
        """List persisted memory items filtered by category, status, project, or session."""
        stmt = sa.select(memory_items_table)
        if categories:
            stmt = stmt.where(memory_items_table.c.category.in_([c.value for c in categories]))
        if statuses:
            stmt = stmt.where(memory_items_table.c.approval_status.in_([s.value for s in statuses]))
        if project_key is not None:
            stmt = stmt.where(memory_items_table.c.project_key == project_key)
        if session_id is not None:
            stmt = stmt.where(memory_items_table.c.session_id == session_id)
        stmt = stmt.order_by(
            memory_items_table.c.importance.desc(),
            memory_items_table.c.updated_at.desc(),
        ).limit(max(1, limit))
        with self._db.session_scope() as session:
            rows = session.execute(stmt).mappings().all()
            return tuple(_row_to_record(r) for r in rows)

    def search_fts_scores(
        self,
        query: str,
        *,
        limit: int = 50,
        statuses: Sequence[MemoryApprovalStatus] | None = None,
    ) -> dict[str, float]:
        """Query FTS5 index and return normalized [0.0, 1.0] lexical boost scores by memory_id."""
        fts_expr = _build_fts_query(query)
        if not fts_expr:
            return {}
        with self._db.session_scope() as session:
            if statuses:
                status_vals = [s.value for s in statuses]
                stmt = sa.text(
                    "SELECT f.memory_id AS memory_id, bm25(memory_items_fts) AS rank "
                    "FROM memory_items_fts AS f "
                    "JOIN memory_items AS m ON m.id = f.memory_id "
                    "WHERE memory_items_fts MATCH :expr "
                    "AND m.approval_status IN :statuses "
                    "ORDER BY rank LIMIT :lim"
                ).bindparams(sa.bindparam("statuses", expanding=True))
                params: dict[str, object] = {
                    "expr": fts_expr,
                    "statuses": status_vals,
                    "lim": max(1, limit),
                }
            else:
                stmt = sa.text(
                    "SELECT memory_id, bm25(memory_items_fts) AS rank "
                    "FROM memory_items_fts "
                    "WHERE memory_items_fts MATCH :expr "
                    "ORDER BY rank LIMIT :lim"
                )
                params = {"expr": fts_expr, "lim": max(1, limit)}
            rows = session.execute(stmt, params).mappings().all()
        scores: dict[str, float] = {}
        for idx, row in enumerate(rows):
            mid = str(row["memory_id"])
            scores[mid] = round(1.0 / (1.0 + (idx * 0.2)), 4)
        return scores

    def record_access(self, memory_ids: Sequence[str], accessed_at: datetime) -> None:
        """Increment access counters and update last_accessed_at for retrieved items."""
        ids = tuple(dict.fromkeys(memory_ids))
        if not ids:
            return
        with self._db.session_scope() as session:
            session.execute(
                memory_items_table.update()
                .where(memory_items_table.c.id.in_(ids))
                .values(
                    access_count=memory_items_table.c.access_count + 1,
                    last_accessed_at=accessed_at,
                )
            )

    def mark_expired(self, now: datetime) -> int:
        """Transition all non-expired items whose expires_at <= now to EXPIRED."""
        with self._db.session_scope() as session:
            res = session.execute(
                memory_items_table.update()
                .where(memory_items_table.c.expires_at.is_not(None))
                .where(memory_items_table.c.expires_at <= now)
                .where(memory_items_table.c.approval_status != MemoryApprovalStatus.EXPIRED.value)
                .values(
                    approval_status=MemoryApprovalStatus.EXPIRED.value,
                    updated_at=now,
                )
            )
            return int(res.rowcount or 0)

    def delete_by_id(self, memory_id: str) -> bool:
        """Delete a memory item and its FTS5 entry permanently."""
        with self._db.session_scope() as session:
            session.execute(
                sa.text("DELETE FROM memory_items_fts WHERE memory_id = :mid"),
                {"mid": memory_id},
            )
            res = session.execute(
                memory_items_table.delete().where(memory_items_table.c.id == memory_id)
            )
            return bool(res.rowcount and res.rowcount > 0)

    def purge_statuses(self, statuses: Sequence[MemoryApprovalStatus]) -> int:
        """Permanently purge all memories in the specified statuses."""
        if not statuses:
            return 0
        status_vals = [s.value for s in statuses]
        with self._db.session_scope() as session:
            ids = [
                str(r[0])
                for r in session.execute(
                    sa.select(memory_items_table.c.id).where(
                        memory_items_table.c.approval_status.in_(status_vals)
                    )
                ).all()
            ]
            if not ids:
                return 0
            for mid in ids:
                session.execute(
                    sa.text("DELETE FROM memory_items_fts WHERE memory_id = :mid"),
                    {"mid": mid},
                )
            res = session.execute(
                memory_items_table.delete().where(memory_items_table.c.id.in_(ids))
            )
            return int(res.rowcount or 0)

    def get_stats(self) -> MemoryStats:
        """Return aggregate counts across statuses and categories."""
        with self._db.session_scope() as session:
            rows = session.execute(
                sa.select(
                    memory_items_table.c.category,
                    memory_items_table.c.approval_status,
                )
            ).all()
        by_cat: dict[str, int] = {c.value: 0 for c in MemoryCategory}
        approved = 0
        pending = 0
        rejected = 0
        expired = 0
        for cat, status in rows:
            cat_str = str(cat)
            by_cat[cat_str] = by_cat.get(cat_str, 0) + 1
            if status == MemoryApprovalStatus.APPROVED.value:
                approved += 1
            elif status == MemoryApprovalStatus.PENDING_REVIEW.value:
                pending += 1
            elif status == MemoryApprovalStatus.REJECTED.value:
                rejected += 1
            elif status == MemoryApprovalStatus.EXPIRED.value:
                expired += 1
        return MemoryStats(
            total_count=len(rows),
            approved_count=approved,
            pending_review_count=pending,
            rejected_count=rejected,
            expired_count=expired,
            counts_by_category=by_cat,
        )

    @staticmethod
    def utc_now() -> datetime:
        """Return current timezone-aware UTC timestamp."""
        return datetime.now(UTC)
