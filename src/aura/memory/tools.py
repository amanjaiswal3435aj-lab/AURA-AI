"""Controlled, policy-checked memory tools for Phase 10B."""

from typing import Any

from pydantic import Field

from aura.memory.contracts import (
    MemoryApprovalStatus,
    MemoryCategory,
    MemoryError,
    MemoryOrigin,
    MemoryProvenance,
    MemoryWriteAuthority,
    MemoryWriteRequest,
)
from aura.memory.service import MemoryService
from aura.tools.base import BaseTool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)

_VALID_MEMORY_CATEGORIES = tuple(c.value for c in MemoryCategory)
_PERSISTENT_MEMORY_CATEGORIES = tuple(
    c.value for c in MemoryCategory if c is not MemoryCategory.WORKING
)


def _parse_category(
    raw: str | None,
    *,
    persistent_only: bool = False,
) -> MemoryCategory | None:
    if not raw or not raw.strip():
        return None
    normalized = raw.strip().lower()
    allowed = _PERSISTENT_MEMORY_CATEGORIES if persistent_only else _VALID_MEMORY_CATEGORIES
    try:
        parsed = MemoryCategory(normalized)
    except ValueError as exc:
        valid = ", ".join(allowed)
        raise ValueError(f"Unknown memory category {raw!r}. Valid categories: {valid}.") from exc
    if persistent_only and parsed == MemoryCategory.WORKING:
        valid = ", ".join(_PERSISTENT_MEMORY_CATEGORIES)
        raise ValueError(
            f"Use working scratchpad APIs for temporary working memory. Valid categories: {valid}."
        )
    return parsed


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
            "provenance": h.record.provenance.model_dump(mode="json"),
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
    cat = _parse_category(category, persistent_only=True)
    if cat is None:
        valid = ", ".join(_PERSISTENT_MEMORY_CATEGORIES)
        raise ValueError(f"Memory category is required. Valid categories: {valid}.")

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
    if cat == MemoryCategory.WORKING:
        return {
            "scope_label": MemoryCategory.WORKING.value,
            "item_count": 0,
            "approved_count": 0,
            "category_counts": {},
            "summary_text": "Working memory is temporary and excluded from persistent summaries.",
            "highlights": [],
            "provenance": [],
            "note": "Working memory is temporary and excluded from persistent summaries.",
        }
    target_categories = (
        (cat,)
        if cat is not None
        else tuple(c for c in MemoryCategory if c != MemoryCategory.WORKING)
    )
    summary = await memory_service.summarize(
        category=cat,
        project_key=project_key,
        include_pending=False,
        include_working=False,
    )
    approved_records = await memory_service.list_memories(
        categories=target_categories,
        statuses=(MemoryApprovalStatus.APPROVED,),
        project_key=project_key,
        limit=300,
    )
    provenance_items = [
        {
            "memory_id": rec.memory_id,
            "category": rec.category.value,
            "title": rec.title,
            "origin": rec.origin.value,
            "confidence": rec.confidence,
            "source_type": rec.provenance.source_type,
            "source_id": rec.provenance.source_id,
            "provenance": rec.provenance.model_dump(mode="json"),
        }
        for rec in approved_records
    ]
    return {
        "scope_label": summary.scope_label,
        "item_count": summary.item_count,
        "approved_count": summary.approved_count,
        "category_counts": summary.category_counts,
        "summary_text": summary.summary_text,
        "highlights": list(summary.highlights),
        "provenance": provenance_items,
    }


class MemoryToolOutput(StrictToolModel):
    """Structured output returned by Phase 10 memory tools."""

    allowed: bool
    status: str
    data: dict[str, Any] = Field(default_factory=dict)


class MemorySearchInput(StrictToolModel):
    """Input schema for searching approved persistent memories."""

    query: str = Field(default="", max_length=500)
    category: str | None = Field(
        default=None,
        max_length=32,
        json_schema_extra={"enum": list(_PERSISTENT_MEMORY_CATEGORIES)},
    )
    project_key: str | None = Field(default=None, max_length=128)
    limit: int = Field(default=8, ge=1, le=50)


class MemoryProposeInput(StrictToolModel):
    """Input schema for proposing a memory candidate for user review."""

    category: str = Field(
        min_length=1,
        max_length=32,
        json_schema_extra={"enum": list(_PERSISTENT_MEMORY_CATEGORIES)},
    )
    title: str = Field(min_length=1, max_length=240)
    content: str = Field(min_length=1, max_length=4000)
    confidence: float = Field(default=0.7, ge=0.0, le=1.0)
    uncertainty_note: str | None = Field(default=None, max_length=500)
    importance: float = Field(default=0.5, ge=0.0, le=1.0)
    project_key: str | None = Field(default=None, max_length=128)
    tags: list[str] = Field(default_factory=list)


class MemorySummarizeInput(StrictToolModel):
    """Input schema for summarizing approved memories in a category or project."""

    category: str | None = Field(
        default=None,
        max_length=32,
        json_schema_extra={"enum": list(_PERSISTENT_MEMORY_CATEGORIES)},
    )
    project_key: str | None = Field(default=None, max_length=128)


class _MemoryToolBase:
    """Structural Tool adapter backed by MemoryService."""

    def __init__(
        self,
        memory_service: MemoryService,
        metadata: ToolMetadata,
        input_model: type[StrictToolModel],
    ) -> None:
        self._service = memory_service
        self._metadata = metadata
        self._input_model = input_model

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[StrictToolModel]:
        return self._input_model

    @property
    def output_model(self) -> type[StrictToolModel]:
        return MemoryToolOutput


class MemorySearchTool(_MemoryToolBase):
    """Read-only tool searching approved memories."""

    def __init__(self, memory_service: MemoryService) -> None:
        super().__init__(
            memory_service,
            ToolMetadata(
                name="memory_search",
                description="Search approved persistent memories with provenance and scores.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            MemorySearchInput,
        )

    async def execute(self, params: MemorySearchInput) -> MemoryToolOutput:
        try:
            payload = await memory_search(
                self._service,
                query=params.query,
                category=params.category,
                project_key=params.project_key,
                limit=params.limit,
            )
            return MemoryToolOutput(allowed=True, status="ok", data=payload)
        except (MemoryError, ValueError) as exc:
            return MemoryToolOutput(allowed=False, status="error", data={"error": str(exc)})


class MemoryProposeTool(_MemoryToolBase):
    """Approval-gated tool proposing a memory candidate for user review."""

    def __init__(self, memory_service: MemoryService) -> None:
        super().__init__(
            memory_service,
            ToolMetadata(
                name="memory_propose",
                description="Propose a memory item staged for explicit user review.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.LOCAL_WRITE,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            MemoryProposeInput,
        )

    async def execute(self, params: MemoryProposeInput) -> MemoryToolOutput:
        try:
            payload = await memory_propose(
                self._service,
                category=params.category,
                title=params.title,
                content=params.content,
                confidence=params.confidence,
                uncertainty_note=params.uncertainty_note,
                importance=params.importance,
                project_key=params.project_key,
                tags=params.tags,
            )
            return MemoryToolOutput(allowed=True, status="proposed", data=payload)
        except (MemoryError, ValueError) as exc:
            return MemoryToolOutput(allowed=False, status="error", data={"error": str(exc)})


class MemorySummarizeTool(_MemoryToolBase):
    """Read-only tool summarizing approved memories."""

    def __init__(self, memory_service: MemoryService) -> None:
        super().__init__(
            memory_service,
            ToolMetadata(
                name="memory_summarize",
                description="Summarize approved persistent memories for a category or project.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
                retryable=True,
            ),
            MemorySummarizeInput,
        )

    async def execute(self, params: MemorySummarizeInput) -> MemoryToolOutput:
        try:
            payload = await memory_summarize(
                self._service,
                category=params.category,
                project_key=params.project_key,
            )
            return MemoryToolOutput(allowed=True, status="ok", data=payload)
        except (MemoryError, ValueError) as exc:
            return MemoryToolOutput(allowed=False, status="error", data={"error": str(exc)})


def create_memory_tools(memory_service: MemoryService) -> tuple[BaseTool, ...]:
    """Instantiate controlled Phase 10 memory tools for ToolRegistry registration."""
    return (
        MemorySearchTool(memory_service),
        MemoryProposeTool(memory_service),
        MemorySummarizeTool(memory_service),
    )
