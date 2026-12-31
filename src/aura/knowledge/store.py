"""SQLite WAL + FTS5 persistence store for indexed personal knowledge documents and vectors."""

import asyncio
import json
import re
from array import array
from collections.abc import Sequence
from pathlib import Path

from sqlalchemy import delete, func, select, text

from aura.knowledge.contracts import (
    ChunkLocator,
    DocumentChunk,
    DocumentFormat,
    DocumentMetadata,
    IndexStats,
    KnowledgeStorageError,
    SearchHit,
)
from aura.knowledge.embeddings import cosine_similarity
from aura.storage.database import DatabaseManager
from aura.storage.models import KnowledgeChunkRow, KnowledgeDocumentRow

_FTS_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{2,}")


def _encode_vector(vector: Sequence[float]) -> bytes:
    arr = array("f", (float(v) for v in vector))
    return arr.tobytes()


def _decode_vector(blob: bytes, expected_dim: int) -> list[float]:
    if not blob or expected_dim <= 0:
        return []
    arr = array("f")
    if len(blob) % arr.itemsize != 0:
        return []
    arr.frombytes(blob)
    if len(arr) != expected_dim:
        return []
    return list(arr)


def _normalize_path_key(raw_path: str | Path) -> str:
    return str(Path(raw_path).resolve(strict=False))


def _path_matches_prefix(file_path: str, norm_prefix_lower: str) -> bool:
    """Return True only when file_path equals norm_prefix_lower or is a child path under it."""
    candidate = file_path.lower()
    prefix = norm_prefix_lower.rstrip("\\/")
    if not prefix:
        return True
    if candidate == prefix:
        return True
    return candidate.startswith(prefix + "\\") or candidate.startswith(prefix + "/")


def _make_snippet(text_val: str, query_tokens: Sequence[str], max_len: int = 280) -> str:
    compact = " ".join(text_val.split())
    if len(compact) <= max_len:
        return compact
    lower = compact.lower()
    hit_pos = -1
    for tok in query_tokens:
        pos = lower.find(tok.lower())
        if pos != -1:
            hit_pos = pos
            break
    if hit_pos == -1 or hit_pos < max_len // 3:
        return compact[: max_len - 3].rstrip() + "..."
    start = max(0, hit_pos - max_len // 3)
    end = min(len(compact), start + max_len - 6)
    prefix = "..." if start > 0 else ""
    suffix = "..." if end < len(compact) else ""
    return f"{prefix}{compact[start:end].strip()}{suffix}"


def _build_fts_match_expression(query: str) -> tuple[str, list[str]]:
    tokens = _FTS_TOKEN_RE.findall(query.lower())
    deduped = list(dict.fromkeys(tokens))[:16]
    if not deduped:
        return "", []
    # Double-quote each safe alphanumeric token to avoid FTS5 operator collisions.
    expr = " OR ".join(f'"{tok}"' for tok in deduped)
    return expr, deduped


def _row_to_metadata(row: KnowledgeDocumentRow) -> DocumentMetadata:
    sheets = tuple(json.loads(row.sheet_names_json or "[]"))
    warnings = tuple(json.loads(row.warnings_json or "[]"))
    return DocumentMetadata(
        document_id=row.id,
        file_path=row.file_path,
        root_path=row.root_path,
        relative_path=row.relative_path,
        filename=row.filename,
        extension=row.extension,
        format_kind=DocumentFormat(row.format_kind),
        size_bytes=row.size_bytes,
        modified_at=row.modified_at,
        sha256=row.sha256,
        title=row.title,
        author=row.author,
        page_count=row.page_count,
        sheet_names=sheets,
        line_count=row.line_count,
        chunk_count=row.chunk_count,
        extraction_method=row.extraction_method,
        extraction_warnings=warnings,
        indexed_at=row.indexed_at,
    )


def _row_to_chunk(row: KnowledgeChunkRow) -> DocumentChunk:
    locator = ChunkLocator.model_validate_json(row.locator_json or "{}")
    return DocumentChunk(
        chunk_id=row.id,
        document_id=row.document_id,
        chunk_index=row.chunk_index,
        text=row.text,
        locator=locator,
        location_label=row.location_label,
        char_start=row.char_start,
        char_end=row.char_end,
        token_estimate=row.token_estimate,
        content_sha256=row.content_sha256,
    )


class KnowledgeStore:
    """Atomic SQLite + FTS5 repository for personal documents, chunks, and embeddings."""

    def __init__(self, database: DatabaseManager) -> None:
        self._database = database

    async def upsert_document(
        self,
        metadata: DocumentMetadata,
        chunks: Sequence[DocumentChunk],
        embeddings: Sequence[Sequence[float]],
        *,
        embedding_model: str,
    ) -> DocumentMetadata:
        """Atomically insert or replace a document, its chunks, FTS5 entries, and vectors."""
        if len(chunks) != len(embeddings):
            raise KnowledgeStorageError(
                "Chunk count and embedding count must match when upserting a document."
            )
        return await asyncio.to_thread(
            self._upsert_document_sync,
            metadata,
            list(chunks),
            list(embeddings),
            embedding_model,
        )

    def _upsert_document_sync(
        self,
        metadata: DocumentMetadata,
        chunks: list[DocumentChunk],
        embeddings: list[Sequence[float]],
        embedding_model: str,
    ) -> DocumentMetadata:
        norm_path = _normalize_path_key(metadata.file_path)
        norm_root = _normalize_path_key(metadata.root_path)

        with self._database.session_scope() as session:
            existing = session.execute(
                select(KnowledgeDocumentRow).where(KnowledgeDocumentRow.file_path == norm_path)
            ).scalar_one_or_none()

            doc_id = existing.id if existing is not None else metadata.document_id
            if existing is not None:
                session.execute(
                    text("DELETE FROM knowledge_chunks_fts WHERE document_id = :doc_id"),
                    {"doc_id": doc_id},
                )
                session.execute(
                    delete(KnowledgeChunkRow).where(KnowledgeChunkRow.document_id == doc_id)
                )
                session.flush()
                doc_row = existing
            else:
                doc_row = KnowledgeDocumentRow(id=doc_id, file_path=norm_path)
                session.add(doc_row)

            doc_row.root_path = norm_root
            doc_row.relative_path = metadata.relative_path
            doc_row.filename = metadata.filename
            doc_row.extension = metadata.extension
            doc_row.format_kind = metadata.format_kind.value
            doc_row.size_bytes = metadata.size_bytes
            doc_row.modified_at = metadata.modified_at
            doc_row.sha256 = metadata.sha256
            doc_row.title = metadata.title
            doc_row.author = metadata.author
            doc_row.page_count = metadata.page_count
            doc_row.sheet_names_json = json.dumps(list(metadata.sheet_names))
            doc_row.line_count = metadata.line_count
            doc_row.chunk_count = len(chunks)
            doc_row.extraction_method = metadata.extraction_method
            doc_row.warnings_json = json.dumps(list(metadata.extraction_warnings))
            doc_row.indexed_at = metadata.indexed_at
            session.flush()

            for chunk, vector in zip(chunks, embeddings, strict=True):
                chunk_id = f"{doc_id}:c{chunk.chunk_index:04d}"
                chunk_row = KnowledgeChunkRow(
                    id=chunk_id,
                    document_id=doc_id,
                    chunk_index=chunk.chunk_index,
                    text=chunk.text,
                    location_label=chunk.location_label,
                    locator_json=chunk.locator.model_dump_json(),
                    char_start=chunk.char_start,
                    char_end=chunk.char_end,
                    token_estimate=chunk.token_estimate,
                    content_sha256=chunk.content_sha256,
                    embedding_model=embedding_model,
                    embedding_dim=len(vector),
                    embedding_blob=_encode_vector(vector),
                )
                session.add(chunk_row)
                session.execute(
                    text(
                        "INSERT INTO knowledge_chunks_fts "
                        "(chunk_id, document_id, title, location_label, content) "
                        "VALUES (:chunk_id, :document_id, :title, :location_label, :content)"
                    ),
                    {
                        "chunk_id": chunk_id,
                        "document_id": doc_id,
                        "title": metadata.title,
                        "location_label": chunk.location_label,
                        "content": chunk.text,
                    },
                )

            session.flush()
            return _row_to_metadata(doc_row)

    async def get_document(self, document_id: str) -> DocumentMetadata | None:
        return await asyncio.to_thread(self._get_document_sync, document_id)

    def _get_document_sync(self, document_id: str) -> DocumentMetadata | None:
        with self._database.session_scope() as session:
            row = session.get(KnowledgeDocumentRow, document_id)
            return _row_to_metadata(row) if row is not None else None

    async def get_document_by_path(self, file_path: str | Path) -> DocumentMetadata | None:
        return await asyncio.to_thread(self._get_document_by_path_sync, file_path)

    def _get_document_by_path_sync(self, file_path: str | Path) -> DocumentMetadata | None:
        norm_path = _normalize_path_key(file_path)
        with self._database.session_scope() as session:
            row = session.execute(
                select(KnowledgeDocumentRow).where(KnowledgeDocumentRow.file_path == norm_path)
            ).scalar_one_or_none()
            return _row_to_metadata(row) if row is not None else None

    async def list_documents(
        self,
        *,
        root_path: str | Path | None = None,
        format_kind: DocumentFormat | None = None,
        limit: int = 200,
    ) -> list[DocumentMetadata]:
        return await asyncio.to_thread(
            self._list_documents_sync,
            root_path,
            format_kind,
            limit,
        )

    def _list_documents_sync(
        self,
        root_path: str | Path | None,
        format_kind: DocumentFormat | None,
        limit: int,
    ) -> list[DocumentMetadata]:
        with self._database.session_scope() as session:
            stmt = select(KnowledgeDocumentRow).order_by(KnowledgeDocumentRow.relative_path.asc())
            if root_path is not None:
                stmt = stmt.where(KnowledgeDocumentRow.root_path == _normalize_path_key(root_path))
            if format_kind is not None:
                stmt = stmt.where(KnowledgeDocumentRow.format_kind == format_kind.value)
            stmt = stmt.limit(max(1, limit))
            rows = session.execute(stmt).scalars().all()
            return [_row_to_metadata(r) for r in rows]

    async def list_document_chunks(self, document_id: str) -> list[DocumentChunk]:
        return await asyncio.to_thread(self._list_document_chunks_sync, document_id)

    def _list_document_chunks_sync(self, document_id: str) -> list[DocumentChunk]:
        with self._database.session_scope() as session:
            rows = (
                session.execute(
                    select(KnowledgeChunkRow)
                    .where(KnowledgeChunkRow.document_id == document_id)
                    .order_by(KnowledgeChunkRow.chunk_index.asc())
                )
                .scalars()
                .all()
            )
            return [_row_to_chunk(r) for r in rows]

    async def delete_document(self, document_id: str) -> bool:
        return await asyncio.to_thread(self._delete_document_sync, document_id)

    def _delete_document_sync(self, document_id: str) -> bool:
        with self._database.session_scope() as session:
            row = session.get(KnowledgeDocumentRow, document_id)
            if row is None:
                return False
            session.execute(
                text("DELETE FROM knowledge_chunks_fts WHERE document_id = :doc_id"),
                {"doc_id": document_id},
            )
            session.delete(row)
            session.flush()
            return True

    async def delete_document_by_path(self, file_path: str | Path) -> bool:
        return await asyncio.to_thread(self._delete_document_by_path_sync, file_path)

    def _delete_document_by_path_sync(self, file_path: str | Path) -> bool:
        norm_path = _normalize_path_key(file_path)
        with self._database.session_scope() as session:
            row = session.execute(
                select(KnowledgeDocumentRow).where(KnowledgeDocumentRow.file_path == norm_path)
            ).scalar_one_or_none()
            if row is None:
                return False
            session.execute(
                text("DELETE FROM knowledge_chunks_fts WHERE document_id = :doc_id"),
                {"doc_id": row.id},
            )
            session.delete(row)
            session.flush()
            return True

    async def delete_documents_not_in_paths(
        self,
        root_path: str | Path,
        active_file_paths: Sequence[str | Path],
    ) -> int:
        return await asyncio.to_thread(
            self._delete_documents_not_in_paths_sync,
            root_path,
            active_file_paths,
        )

    def _delete_documents_not_in_paths_sync(
        self,
        root_path: str | Path,
        active_file_paths: Sequence[str | Path],
    ) -> int:
        norm_root = _normalize_path_key(root_path)
        keep_set = {_normalize_path_key(p) for p in active_file_paths}
        removed = 0
        with self._database.session_scope() as session:
            rows = (
                session.execute(
                    select(KnowledgeDocumentRow).where(KnowledgeDocumentRow.root_path == norm_root)
                )
                .scalars()
                .all()
            )
            for row in rows:
                if row.file_path not in keep_set:
                    session.execute(
                        text("DELETE FROM knowledge_chunks_fts WHERE document_id = :doc_id"),
                        {"doc_id": row.id},
                    )
                    session.delete(row)
                    removed += 1
            session.flush()
        return removed

    async def get_stats(self) -> IndexStats:
        return await asyncio.to_thread(self._get_stats_sync)

    def _get_stats_sync(self) -> IndexStats:
        with self._database.session_scope() as session:
            doc_count = int(
                session.execute(select(func.count(KnowledgeDocumentRow.id))).scalar_one() or 0
            )
            chunk_count = int(
                session.execute(select(func.count(KnowledgeChunkRow.id))).scalar_one() or 0
            )
            roots = tuple(
                sorted(
                    r
                    for r in session.execute(
                        select(KnowledgeDocumentRow.root_path).distinct()
                    ).scalars()
                    if r
                )
            )
            fmt_rows = session.execute(
                select(
                    KnowledgeDocumentRow.format_kind, func.count(KnowledgeDocumentRow.id)
                ).group_by(KnowledgeDocumentRow.format_kind)
            ).all()
            formats = {str(fmt): int(cnt) for fmt, cnt in fmt_rows}
            last_indexed = session.execute(
                select(func.max(KnowledgeDocumentRow.indexed_at))
            ).scalar_one_or_none()
            return IndexStats(
                document_count=doc_count,
                chunk_count=chunk_count,
                tracked_roots=roots,
                formats=formats,
                last_indexed_at=last_indexed,
            )

    async def keyword_search(
        self,
        query: str,
        *,
        limit: int = 20,
        format_kind: DocumentFormat | None = None,
        path_prefix: str | None = None,
        document_ids: Sequence[str] | None = None,
    ) -> list[SearchHit]:
        return await asyncio.to_thread(
            self._keyword_search_sync,
            query,
            limit,
            format_kind,
            path_prefix,
            list(document_ids) if document_ids else None,
        )

    def _keyword_search_sync(
        self,
        query: str,
        limit: int,
        format_kind: DocumentFormat | None,
        path_prefix: str | None,
        document_ids: list[str] | None,
    ) -> list[SearchHit]:
        match_expr, tokens = _build_fts_match_expression(query)
        if not match_expr:
            return []

        norm_prefix = _normalize_path_key(path_prefix).lower() if path_prefix else None
        doc_id_set = set(document_ids) if document_ids else None

        with self._database.session_scope() as session:
            fts_rows = session.execute(
                text(
                    "SELECT chunk_id, bm25(knowledge_chunks_fts) AS rank "
                    "FROM knowledge_chunks_fts "
                    "WHERE knowledge_chunks_fts MATCH :expr "
                    "ORDER BY rank ASC "
                    "LIMIT :lim"
                ),
                {"expr": match_expr, "lim": max(limit * 4, 40)},
            ).all()

            if not fts_rows:
                return []

            chunk_ids = [str(r[0]) for r in fts_rows]
            rank_by_id = {str(r[0]): float(r[1]) for r in fts_rows}

            joined = session.execute(
                select(KnowledgeChunkRow, KnowledgeDocumentRow)
                .join(
                    KnowledgeDocumentRow,
                    KnowledgeChunkRow.document_id == KnowledgeDocumentRow.id,
                )
                .where(KnowledgeChunkRow.id.in_(chunk_ids))
            ).all()

            row_map = {chunk_row.id: (chunk_row, doc_row) for chunk_row, doc_row in joined}
            hits: list[SearchHit] = []
            for cid in chunk_ids:
                pair = row_map.get(cid)
                if pair is None:
                    continue
                chunk_row, doc_row = pair
                if format_kind is not None and doc_row.format_kind != format_kind.value:
                    continue
                if doc_id_set is not None and doc_row.id not in doc_id_set:
                    continue
                if norm_prefix and not _path_matches_prefix(doc_row.file_path, norm_prefix):
                    continue

                raw_bm25 = rank_by_id.get(cid, 0.0)
                # SQLite bm25() returns negative values (more negative = stronger match).
                bm25_mag = abs(raw_bm25)
                score = round(bm25_mag / (1.0 + bm25_mag) if bm25_mag > 0 else 0.5, 6)
                locator = ChunkLocator.model_validate_json(chunk_row.locator_json or "{}")
                hits.append(
                    SearchHit(
                        chunk_id=chunk_row.id,
                        document_id=doc_row.id,
                        file_path=doc_row.file_path,
                        relative_path=doc_row.relative_path,
                        title=doc_row.title,
                        format_kind=DocumentFormat(doc_row.format_kind),
                        location_label=chunk_row.location_label,
                        snippet=_make_snippet(chunk_row.text, tokens),
                        text=chunk_row.text,
                        keyword_score=score,
                        semantic_score=0.0,
                        combined_score=score,
                        locator=locator,
                    )
                )
                if len(hits) >= limit:
                    break
            return hits

    async def semantic_search(
        self,
        query_vector: Sequence[float],
        query_text: str,
        *,
        limit: int = 20,
        format_kind: DocumentFormat | None = None,
        path_prefix: str | None = None,
        document_ids: Sequence[str] | None = None,
    ) -> list[SearchHit]:
        return await asyncio.to_thread(
            self._semantic_search_sync,
            list(query_vector),
            query_text,
            limit,
            format_kind,
            path_prefix,
            list(document_ids) if document_ids else None,
        )

    def _semantic_search_sync(
        self,
        query_vector: list[float],
        query_text: str,
        limit: int,
        format_kind: DocumentFormat | None,
        path_prefix: str | None,
        document_ids: list[str] | None,
    ) -> list[SearchHit]:
        if not query_vector:
            return []

        norm_prefix = _normalize_path_key(path_prefix).lower() if path_prefix else None
        tokens = _FTS_TOKEN_RE.findall(query_text.lower())

        with self._database.session_scope() as session:
            stmt = select(KnowledgeChunkRow, KnowledgeDocumentRow).join(
                KnowledgeDocumentRow,
                KnowledgeChunkRow.document_id == KnowledgeDocumentRow.id,
            )
            if format_kind is not None:
                stmt = stmt.where(KnowledgeDocumentRow.format_kind == format_kind.value)
            if document_ids:
                stmt = stmt.where(KnowledgeDocumentRow.id.in_(document_ids))

            scored: list[tuple[float, KnowledgeChunkRow, KnowledgeDocumentRow]] = []
            for chunk_row, doc_row in session.execute(stmt).all():
                if norm_prefix and not _path_matches_prefix(doc_row.file_path, norm_prefix):
                    continue
                vec = _decode_vector(chunk_row.embedding_blob, chunk_row.embedding_dim)
                if len(vec) != len(query_vector):
                    continue
                sim = cosine_similarity(query_vector, vec)
                if sim <= 0.0:
                    continue
                scored.append((sim, chunk_row, doc_row))

            scored.sort(key=lambda item: item[0], reverse=True)
            hits: list[SearchHit] = []
            for sim, chunk_row, doc_row in scored[:limit]:
                locator = ChunkLocator.model_validate_json(chunk_row.locator_json or "{}")
                score = round(sim, 6)
                hits.append(
                    SearchHit(
                        chunk_id=chunk_row.id,
                        document_id=doc_row.id,
                        file_path=doc_row.file_path,
                        relative_path=doc_row.relative_path,
                        title=doc_row.title,
                        format_kind=DocumentFormat(doc_row.format_kind),
                        location_label=chunk_row.location_label,
                        snippet=_make_snippet(chunk_row.text, tokens),
                        text=chunk_row.text,
                        keyword_score=0.0,
                        semantic_score=score,
                        combined_score=score,
                        locator=locator,
                    )
                )
            return hits
