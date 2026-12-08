"""Controlled, policy-checked memory tools for Phase 10B."""

from typing import Any

from aura.memory.contracts import (
    MemoryCategory,
    MemoryOrigin,
    MemoryProvenance,
    MemoryWriteAuthority,
    MemoryWriteRequest,
)
from aura.memory.service import MemoryService


def _parse_category(raw: str | None) -> MemoryCategory | None:
    if not raw or not raw.strip():
        return None
    return MemoryCategory(raw.strip().lower())


async def memory_search(
    memory_service: MemoryService,
    *,
    query: str = "",
    category: str | None = None,
    project_key: str | None = None,
    limit: int = 8,
) -> dict[str, Any]:
    """Search approved, non-expired memories across sessions with provenance and scores."""
    cat = _parse_category(category)
    if cat == MemoryCategory.WORKING:
        return {
            "query": query,
            "count": 0,
            "items": [],
            "note": "Working memory is temporary and excluded from persistent search.",
        }
    hits = await memory_service.retrieve(
        query,
        categories=(cat,) if cat is not None else None,
        project_key=project_key,
        include_working=False,
        include_pending=False,
        limit=max(1, min(50, limit)),
    )
    items = [
        {
            "memory_id": h.record.memory_id,
            "category": h.record.category.value,
            "title": h.record.title,
            "content": h.record.content,
            "origin": h.record.origin.value,
            "confidence": h.record.confidence,
            "importance": h.record.importance,
            "score": h.score,
            "source_type": h.record.provenance.source_type,
            "source_id": h.record.provenance.source_id,
            "tags": list(h.record.tags),
        }
        for h in hits
    ]
    return {
        "query": query,
        "count": len(items),
        "items": items,
    }


async def memory_propose(
    memory_service: MemoryService,
    *,
    category: str,
    title: str,
    content: str,
    confidence: float = 0.7,
    uncertainty_note: str | None = None,
    importance: float = 0.5,
    source_type: str = "agent_tool",
    source_id: str | None = None,
    project_key: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Stage a memory candidate for user review without silently promoting to permanent."""
    cat = MemoryCategory(category.strip().lower())
    if cat == MemoryCategory.WORKING:
        raise ValueError("Use working scratchpad APIs for temporary working memory.")

    req = MemoryWriteRequest(
        category=cat,
        title=title,
        content=content,
        origin=MemoryOrigin.INFERRED,
        authority=MemoryWriteAuthority.AGENT_PROPOSAL,
        confidence=confidence,
        uncertainty_note=uncertainty_note or "Proposed by agent; requires user review.",
        importance=importance,
        provenance=MemoryProvenance(
            source_type=source_type,
            source_id=source_id,
        ),
        tags=tuple(tags or ()),
        project_key=project_key,
    )
    res = await memory_service.write_memory(req)
    return {
        "memory_id": res.record.memory_id,
        "created": res.created,
        "deduplicated": res.deduplicated,
        "approval_status": res.record.approval_status.value,
        "requires_user_review": res.requires_user_review,
        "notice": res.notice,
    }


async def memory_summarize(
    memory_service: MemoryService,
    *,
    category: str | None = None,
    project_key: str | None = None,
) -> dict[str, Any]:
    """Summarize approved memories in a category or project scope."""
    cat = _parse_category(category)
    summary = await memory_service.summarize(
        category=cat,
        project_key=project_key,
        include_pending=False,
    )
    return {
        "scope_label": summary.scope_label,
        "item_count": summary.item_count,
        "approved_count": summary.approved_count,
        "category_counts": summary.category_counts,
        "summary_text": summary.summary_text,
    }
