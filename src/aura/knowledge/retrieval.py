"""Hybrid keyword (FTS5 BM25) + semantic (cosine) retrieval with Reciprocal Rank Fusion."""

from collections.abc import Sequence

from aura.knowledge.contracts import (
    DocumentFormat,
    KnowledgeSearchError,
    SearchHit,
    SearchMode,
)
from aura.knowledge.embeddings import EmbeddingProvider
from aura.knowledge.store import KnowledgeStore


def fuse_search_hits(
    keyword_hits: Sequence[SearchHit],
    semantic_hits: Sequence[SearchHit],
    *,
    top_k: int = 6,
    rrf_k: int = 40,
    keyword_weight: float = 0.55,
    semantic_weight: float = 0.45,
) -> list[SearchHit]:
    """Combine keyword and semantic rankings using weighted Reciprocal Rank Fusion."""
    by_chunk: dict[str, SearchHit] = {}
    kw_scores: dict[str, float] = {}
    sem_scores: dict[str, float] = {}
    rrf_scores: dict[str, float] = {}

    for rank, hit in enumerate(keyword_hits, start=1):
        by_chunk[hit.chunk_id] = hit
        kw_scores[hit.chunk_id] = hit.keyword_score
        rrf_scores[hit.chunk_id] = rrf_scores.get(hit.chunk_id, 0.0) + (
            keyword_weight / (rrf_k + rank)
        )

    for rank, hit in enumerate(semantic_hits, start=1):
        if hit.chunk_id not in by_chunk:
            by_chunk[hit.chunk_id] = hit
        sem_scores[hit.chunk_id] = hit.semantic_score
        rrf_scores[hit.chunk_id] = rrf_scores.get(hit.chunk_id, 0.0) + (
            semantic_weight / (rrf_k + rank)
        )

    if not by_chunk:
        return []

    max_possible_rrf = (keyword_weight + semantic_weight) / (rrf_k + 1)
    fused: list[SearchHit] = []
    for chunk_id, base_hit in by_chunk.items():
        kw = kw_scores.get(chunk_id, 0.0)
        sem = sem_scores.get(chunk_id, 0.0)
        if kw <= 0.0 and sem < 0.15:
            continue
        norm_rrf = rrf_scores.get(chunk_id, 0.0) / max_possible_rrf
        signal_gate = min(1.0, max(kw, sem) / 0.25)
        direct_blend = (0.55 * kw) + (0.45 * sem)
        combined = round(min(1.0, (0.5 * norm_rrf * signal_gate) + (0.5 * direct_blend)), 6)
        fused.append(
            base_hit.model_copy(
                update={
                    "keyword_score": round(kw, 6),
                    "semantic_score": round(sem, 6),
                    "combined_score": combined,
                }
            )
        )

    fused.sort(
        key=lambda h: (h.combined_score, h.keyword_score, h.semantic_score),
        reverse=True,
    )
    return fused[: max(1, top_k)]


class HybridRetriever:
    """Executes keyword, semantic, or hybrid RRF search over the local KnowledgeStore."""

    def __init__(
        self,
        store: KnowledgeStore,
        embedder: EmbeddingProvider,
    ) -> None:
        self._store = store
        self._embedder = embedder

    async def search(
        self,
        query: str,
        *,
        top_k: int = 6,
        mode: SearchMode = SearchMode.HYBRID,
        format_kind: DocumentFormat | None = None,
        path_prefix: str | None = None,
        document_ids: Sequence[str] | None = None,
        min_score: float = 0.0,
    ) -> list[SearchHit]:
        """Search indexed chunks using keyword, semantic, or hybrid RRF ranking."""
        clean_query = query.strip()
        if not clean_query:
            raise KnowledgeSearchError("Search query must not be empty.")

        candidate_limit = max(top_k * 3, 18)

        if mode is SearchMode.KEYWORD:
            hits = await self._store.keyword_search(
                clean_query,
                limit=top_k,
                format_kind=format_kind,
                path_prefix=path_prefix,
                document_ids=document_ids,
            )
            return [h for h in hits if h.combined_score >= min_score]

        vectors = await self._embedder.embed_texts([clean_query])
        query_vec = vectors[0] if vectors else []

        if mode is SearchMode.SEMANTIC:
            hits = await self._store.semantic_search(
                query_vec,
                clean_query,
                limit=top_k,
                format_kind=format_kind,
                path_prefix=path_prefix,
                document_ids=document_ids,
            )
            return [h for h in hits if h.combined_score >= min_score]

        kw_hits = await self._store.keyword_search(
            clean_query,
            limit=candidate_limit,
            format_kind=format_kind,
            path_prefix=path_prefix,
            document_ids=document_ids,
        )
        sem_hits = await self._store.semantic_search(
            query_vec,
            clean_query,
            limit=candidate_limit,
            format_kind=format_kind,
            path_prefix=path_prefix,
            document_ids=document_ids,
        )
        fused = fuse_search_hits(kw_hits, sem_hits, top_k=top_k)
        return [h for h in fused if h.combined_score >= min_score]
