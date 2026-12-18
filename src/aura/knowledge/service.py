"""Managed lifecycle service orchestrating personal knowledge indexing, retrieval, and RAG."""

import asyncio
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from aura.ai.manager import AIProviderManager
from aura.knowledge.chunker import chunk_extracted_document
from aura.knowledge.contracts import (
    DocumentComparison,
    DocumentFormat,
    DocumentMetadata,
    DocumentSummary,
    GroundedAnswer,
    IndexReport,
    IndexStats,
    KnowledgeConfig,
    KnowledgeError,
    SearchHit,
    SearchMode,
)
from aura.knowledge.discovery import discover_supported_files
from aura.knowledge.embeddings import (
    EmbeddingProvider,
    HashedEmbeddingProvider,
    OllamaEmbeddingProvider,
)
from aura.knowledge.extractors import (
    ImageTextExtractor,
    OllamaVisionImageExtractor,
    extract_document,
)
from aura.knowledge.rag import (
    compare_indexed_documents,
    summarize_indexed_document,
    synthesize_grounded_answer,
)
from aura.knowledge.retrieval import HybridRetriever
from aura.knowledge.store import KnowledgeStore
from aura.storage.database import DatabaseManager
from aura.tools.path_security import normalize_approved_roots, resolve_approved_path


class KnowledgeService:
    """Lifecycle-managed PKM service for indexing, search, RAG, summarization, and comparison."""

    def __init__(
        self,
        database: DatabaseManager,
        config: KnowledgeConfig | None = None,
        *,
        approved_directories: Sequence[Path] = (),
        ai_manager: AIProviderManager | None = None,
        embedder: EmbeddingProvider | None = None,
        image_extractor: ImageTextExtractor | None = None,
        allow_cloud_sensitive_data: bool = False,
    ) -> None:
        self._config = config or KnowledgeConfig()
        self._approved_roots = normalize_approved_roots(approved_directories)
        self._ai_manager = ai_manager
        self._allow_cloud_sensitive_data = allow_cloud_sensitive_data
        self._store = KnowledgeStore(database)

        fallback_embedder = HashedEmbeddingProvider(dimensions=self._config.embedding_dimensions)
        if embedder is not None:
            self._embedder: EmbeddingProvider = embedder
        elif self._config.embedding_model:
            self._embedder = OllamaEmbeddingProvider(
                model=self._config.embedding_model,
                base_url=self._config.ollama_base_url,
                fallback=fallback_embedder,
            )
        else:
            self._embedder = fallback_embedder

        if image_extractor is not None:
            self._image_extractor: ImageTextExtractor | None = image_extractor
        elif self._config.enable_image_vision and self._config.vision_model:
            self._image_extractor = OllamaVisionImageExtractor(
                model=self._config.vision_model,
                base_url=self._config.ollama_base_url,
                timeout_seconds=self._config.vision_timeout_seconds,
                num_ctx=self._config.ollama_num_ctx,
            )
        else:
            self._image_extractor = None

        self._retriever = HybridRetriever(self._store, self._embedder)
        self._lock = asyncio.Lock()
        self._started = False
        self._stopped = False

    @property
    def name(self) -> str:
        """Lifecycle component identifier."""
        return "knowledge_service"

    @property
    def config(self) -> KnowledgeConfig:
        """Return immutable knowledge management configuration."""
        return self._config

    @property
    def approved_directories(self) -> tuple[Path, ...]:
        """Return canonical approved root directories configured for indexing."""
        return self._approved_roots

    @property
    def is_started(self) -> bool:
        return self._started

    async def start(self) -> None:
        """Mark the knowledge service ready after DatabaseManager has started."""
        async with self._lock:
            self._stopped = False
            self._started = True

    async def stop(self) -> None:
        """Stop accepting new mutations and close pooled HTTP clients cleanly."""
        async with self._lock:
            self._stopped = True
            self._started = False
        for component in (self._embedder, self._image_extractor):
            aclose = getattr(component, "aclose", None)
            if callable(aclose):
                await aclose()

    def _ensure_ready(self) -> None:
        if self._stopped:
            raise KnowledgeError("KnowledgeService has been shut down.")

    async def index_directory(
        self,
        directory: str | Path,
        *,
        recursive: bool = True,
        force_reindex: bool = False,
        prune_missing: bool = True,
    ) -> IndexReport:
        """Discover, extract, chunk, embed, and upsert all supported files in an approved folder."""
        self._ensure_ready()
        if not self._approved_roots:
            raise KnowledgeError(
                "Cannot index directory because no approved directories are configured."
            )

        started_mono = time.monotonic()
        async with self._lock:
            self._ensure_ready()
            resolved_root, discovered, skipped_notes = await asyncio.to_thread(
                discover_supported_files,
                directory,
                self._approved_roots,
                max_file_bytes=self._config.max_file_bytes,
                max_files=self._config.max_files_per_index,
                recursive=recursive,
            )

            added = 0
            updated = 0
            unchanged = 0
            errors: list[str] = []
            active_paths: list[Path] = []

            for item in discovered:
                active_paths.append(item.path)
                existing = await self._store.get_document_by_path(item.path)
                if (
                    existing is not None
                    and not force_reindex
                    and existing.sha256 == item.sha256
                    and existing.size_bytes == item.size_bytes
                ):
                    unchanged += 1
                    continue

                try:
                    extracted = await extract_document(
                        item.path,
                        item.format_kind,
                        image_extractor=self._image_extractor,
                    )
                    doc_id = (
                        existing.document_id
                        if existing is not None
                        else f"doc_{uuid.uuid4().hex[:16]}"
                    )
                    chunks = chunk_extracted_document(
                        doc_id,
                        extracted,
                        max_chars=self._config.chunk_max_chars,
                        overlap_chars=self._config.chunk_overlap_chars,
                    )
                    vectors = (
                        await self._embedder.embed_texts([c.text for c in chunks]) if chunks else []
                    )
                    meta = DocumentMetadata(
                        document_id=doc_id,
                        file_path=str(item.path),
                        root_path=str(resolved_root),
                        relative_path=item.relative_path,
                        filename=item.path.name,
                        extension=item.path.suffix.lower(),
                        format_kind=item.format_kind,
                        size_bytes=item.size_bytes,
                        modified_at=item.modified_at,
                        sha256=item.sha256,
                        title=extracted.title or item.path.stem,
                        author=extracted.author,
                        page_count=extracted.page_count,
                        sheet_names=extracted.sheet_names,
                        line_count=extracted.line_count,
                        chunk_count=len(chunks),
                        extraction_method=extracted.extraction_method,
                        extraction_warnings=extracted.warnings,
                        indexed_at=datetime.now(UTC),
                    )
                    await self._store.upsert_document(
                        meta,
                        chunks,
                        vectors,
                        embedding_model=self._embedder.model_id,
                    )
                    if existing is None:
                        added += 1
                    else:
                        updated += 1
                except Exception as exc:
                    errors.append(f"{item.relative_path}: {exc}")

            removed = 0
            if prune_missing:
                removed = await self._store.delete_documents_not_in_paths(
                    resolved_root,
                    active_paths,
                )

            duration_ms = max(0, int((time.monotonic() - started_mono) * 1000))
            return IndexReport(
                root_path=str(resolved_root),
                scanned=len(discovered),
                added=added,
                updated=updated,
                unchanged=unchanged,
                removed=removed,
                skipped=len(skipped_notes),
                errors=tuple(errors),
                duration_ms=duration_ms,
            )

    async def refresh_index(
        self,
        *,
        directory: str | Path | None = None,
        force_reindex: bool = False,
    ) -> list[IndexReport]:
        """Incrementally refresh one approved root or all currently tracked/approved roots."""
        self._ensure_ready()
        if directory is not None:
            return [
                await self.index_directory(
                    directory,
                    recursive=True,
                    force_reindex=force_reindex,
                    prune_missing=True,
                )
            ]

        stats = await self._store.get_stats()
        roots_to_refresh: list[Path] = []
        seen: set[str] = set()
        for raw_root in stats.tracked_roots:
            candidate = Path(raw_root)
            if candidate.exists() and candidate.is_dir():
                try:
                    verified = resolve_approved_path(
                        str(candidate),
                        self._approved_roots,
                        must_exist=True,
                    )
                    if not verified.is_dir():
                        continue
                except Exception:
                    continue
                key = str(verified).lower()
                if key not in seen:
                    seen.add(key)
                    roots_to_refresh.append(verified)

        if not roots_to_refresh:
            for root in self._approved_roots:
                if root.exists() and root.is_dir():
                    key = str(root).lower()
                    if key not in seen:
                        seen.add(key)
                        roots_to_refresh.append(root)

        reports: list[IndexReport] = []
        for root in roots_to_refresh:
            reports.append(
                await self.index_directory(
                    root,
                    recursive=True,
                    force_reindex=force_reindex,
                    prune_missing=True,
                )
            )
        return reports

    async def delete_document(
        self,
        *,
        document_id: str | None = None,
        file_path: str | Path | None = None,
    ) -> bool:
        """Remove one indexed document and its FTS5/vector chunks from the local SQLite index."""
        self._ensure_ready()
        if not document_id and not file_path:
            raise KnowledgeError("Provide either document_id or file_path to delete from index.")
        async with self._lock:
            self._ensure_ready()
            if document_id:
                return await self._store.delete_document(document_id)
            if file_path is None:
                raise KnowledgeError("Either document_id or file_path must be provided.")
            return await self._store.delete_document_by_path(file_path)

    async def get_stats(self) -> IndexStats:
        """Return index counts, tracked roots, format breakdown, and last update timestamp."""
        self._ensure_ready()
        return await self._store.get_stats()

    async def list_documents(
        self,
        *,
        root_path: str | Path | None = None,
        format_kind: DocumentFormat | None = None,
        limit: int = 200,
    ) -> list[DocumentMetadata]:
        """List indexed personal documents with metadata and chunk counts."""
        self._ensure_ready()
        return await self._store.list_documents(
            root_path=root_path,
            format_kind=format_kind,
            limit=limit,
        )

    async def resolve_document(self, identifier: str) -> DocumentMetadata:
        """Resolve a document by document_id, exact file_path, relative_path, or filename."""
        cleaned = identifier.strip()
        if not cleaned:
            raise KnowledgeError("Document identifier must not be empty.")

        by_id = await self._store.get_document(cleaned)
        if by_id is not None:
            return by_id

        by_path = await self._store.get_document_by_path(cleaned)
        if by_path is not None:
            return by_path

        all_docs = await self._store.list_documents(limit=500)
        lower = cleaned.lower().replace("\\", "/")
        for doc in all_docs:
            if doc.relative_path.lower() == lower or doc.filename.lower() == lower:
                return doc

        raise KnowledgeError(f"Indexed document '{identifier}' was not found.")

    async def search(
        self,
        query: str,
        *,
        top_k: int | None = None,
        mode: SearchMode = SearchMode.HYBRID,
        format_kind: DocumentFormat | None = None,
        path_prefix: str | None = None,
        document_ids: Sequence[str] | None = None,
        min_score: float | None = None,
    ) -> list[SearchHit]:
        """Search personal documents using keyword, semantic, or hybrid RRF retrieval."""
        self._ensure_ready()
        return await self._retriever.search(
            query,
            top_k=top_k or self._config.default_top_k,
            mode=mode,
            format_kind=format_kind,
            path_prefix=path_prefix,
            document_ids=document_ids,
            min_score=(self._config.min_relevance_score if min_score is None else min_score),
        )

    async def ask(
        self,
        question: str,
        *,
        top_k: int | None = None,
        mode: SearchMode = SearchMode.HYBRID,
        format_kind: DocumentFormat | None = None,
        path_prefix: str | None = None,
        use_llm_synthesis: bool | None = None,
    ) -> GroundedAnswer:
        """Retrieve relevant document chunks and produce a grounded answer with citations."""
        self._ensure_ready()
        hits = await self.search(
            question,
            top_k=min(
                top_k or self._config.default_top_k,
                self._config.max_context_chunks,
            ),
            mode=mode,
            format_kind=format_kind,
            path_prefix=path_prefix,
        )
        enable_llm = (
            self._config.enable_llm_synthesis if use_llm_synthesis is None else use_llm_synthesis
        )
        return await synthesize_grounded_answer(
            question,
            hits,
            ai_manager=self._ai_manager,
            enable_llm_synthesis=enable_llm,
            allow_cloud_sensitive_data=self._allow_cloud_sensitive_data,
        )

    async def summarize_document(
        self,
        document: str,
        *,
        focus: str = "",
        max_points: int = 5,
        use_llm_synthesis: bool | None = None,
    ) -> DocumentSummary:
        """Summarize one indexed personal document with verified location citations."""
        self._ensure_ready()
        meta = await self.resolve_document(document)
        chunks = await self._store.list_document_chunks(meta.document_id)
        enable_llm = (
            self._config.enable_llm_synthesis if use_llm_synthesis is None else use_llm_synthesis
        )
        return await summarize_indexed_document(
            meta,
            chunks,
            focus=focus,
            max_points=max_points,
            ai_manager=self._ai_manager,
            enable_llm_synthesis=enable_llm,
            allow_cloud_sensitive_data=self._allow_cloud_sensitive_data,
        )

    async def compare_documents(
        self,
        documents: Sequence[str],
        *,
        focus: str = "",
        use_llm_synthesis: bool | None = None,
    ) -> DocumentComparison:
        """Compare 2 to 5 indexed personal documents with grounded citations."""
        self._ensure_ready()
        if len(documents) < 2:
            raise KnowledgeError("Provide at least 2 indexed documents to compare.")
        if len(documents) > 5:
            raise KnowledgeError("A maximum of 5 documents can be compared in one call.")

        docs_with_chunks: list[tuple[DocumentMetadata, list]] = []
        seen_ids: set[str] = set()
        for ident in documents:
            meta = await self.resolve_document(ident)
            if meta.document_id in seen_ids:
                continue
            seen_ids.add(meta.document_id)
            chunks = await self._store.list_document_chunks(meta.document_id)
            docs_with_chunks.append((meta, chunks))

        if len(docs_with_chunks) < 2:
            raise KnowledgeError("Provide at least 2 distinct indexed documents to compare.")

        enable_llm = (
            self._config.enable_llm_synthesis if use_llm_synthesis is None else use_llm_synthesis
        )
        return await compare_indexed_documents(
            docs_with_chunks,
            focus=focus,
            ai_manager=self._ai_manager,
            enable_llm_synthesis=enable_llm,
            allow_cloud_sensitive_data=self._allow_cloud_sensitive_data,
        )
