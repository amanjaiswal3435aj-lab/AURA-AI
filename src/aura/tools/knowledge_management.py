"""Controlled Phase 9 Personal Knowledge Management tools backed by KnowledgeService."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import Field

from aura.knowledge.contracts import (
    DocumentComparison,
    DocumentFormat,
    DocumentMetadata,
    DocumentSummary,
    GroundedAnswer,
    IndexReport,
    IndexStats,
    KnowledgeError,
    SearchHit,
    SearchMode,
)
from aura.tools.base import BaseTool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError

if TYPE_CHECKING:
    from aura.knowledge.service import KnowledgeService

# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class KnowledgeStatusInput(StrictToolModel):
    """Input schema for checking local personal knowledge index status."""


class KnowledgeStatusOutput(StrictToolModel):
    """Output schema for local knowledge index statistics."""

    stats: IndexStats


class KnowledgeListDocumentsInput(StrictToolModel):
    """Input schema for listing indexed personal documents."""

    root_path: str | None = Field(default=None, min_length=1, max_length=1024)
    format_kind: DocumentFormat | None = None
    limit: int = Field(default=100, ge=1, le=500)


class KnowledgeListDocumentsOutput(StrictToolModel):
    """Output schema for listing indexed personal documents."""

    documents: list[DocumentMetadata]
    count: int = Field(ge=0)


class KnowledgeSearchInput(StrictToolModel):
    """Input schema for keyword, semantic, or hybrid search across personal documents."""

    query: str = Field(min_length=1, max_length=500)
    top_k: int = Field(default=6, ge=1, le=20)
    mode: SearchMode = SearchMode.HYBRID
    format_kind: DocumentFormat | None = None
    path_prefix: str | None = Field(default=None, min_length=1, max_length=1024)


class KnowledgeSearchOutput(StrictToolModel):
    """Output schema for ranked personal knowledge search matches."""

    query: str
    mode: SearchMode
    hits: list[SearchHit]
    count: int = Field(ge=0)


class KnowledgeAskInput(StrictToolModel):
    """Input schema for grounded RAG Q&A over indexed personal documents."""

    question: str = Field(min_length=2, max_length=800)
    top_k: int = Field(default=6, ge=1, le=15)
    mode: SearchMode = SearchMode.HYBRID
    format_kind: DocumentFormat | None = None
    path_prefix: str | None = Field(default=None, min_length=1, max_length=1024)
    use_llm_synthesis: bool | None = None


class KnowledgeAskOutput(StrictToolModel):
    """Output schema for grounded personal-document answers with citations."""

    result: GroundedAnswer


class KnowledgeSummarizeDocumentInput(StrictToolModel):
    """Input schema for summarizing an indexed personal document with citations."""

    document: str = Field(min_length=1, max_length=1024)
    focus: str = Field(default="", max_length=300)
    max_points: int = Field(default=5, ge=1, le=10)
    use_llm_synthesis: bool | None = None


class KnowledgeSummarizeDocumentOutput(StrictToolModel):
    """Output schema for a grounded personal document summary."""

    result: DocumentSummary


class KnowledgeCompareDocumentsInput(StrictToolModel):
    """Input schema for comparing 2 to 5 indexed personal documents."""

    documents: list[str] = Field(min_length=2, max_length=5)
    focus: str = Field(default="", max_length=300)
    use_llm_synthesis: bool | None = None


class KnowledgeCompareDocumentsOutput(StrictToolModel):
    """Output schema for a grounded multi-document comparison."""

    result: DocumentComparison


class KnowledgeIndexDirectoryInput(StrictToolModel):
    """Input schema for indexing all supported documents inside an approved directory."""

    directory: str = Field(min_length=1, max_length=1024)
    recursive: bool = True
    force_reindex: bool = False
    prune_missing: bool = True


class KnowledgeIndexDirectoryOutput(StrictToolModel):
    """Output schema for directory indexing results."""

    report: IndexReport


class KnowledgeRefreshIndexInput(StrictToolModel):
    """Input schema for incrementally refreshing one or all indexed directories."""

    directory: str | None = Field(default=None, min_length=1, max_length=1024)
    force_reindex: bool = False


class KnowledgeRefreshIndexOutput(StrictToolModel):
    """Output schema for incremental index refresh results."""

    reports: list[IndexReport]
    total_added: int = Field(ge=0)
    total_updated: int = Field(ge=0)
    total_removed: int = Field(ge=0)


class KnowledgeDeleteDocumentInput(StrictToolModel):
    """Input schema for removing one document from the local knowledge index."""

    document_id: str | None = Field(default=None, min_length=1, max_length=64)
    file_path: str | None = Field(default=None, min_length=1, max_length=1024)


class KnowledgeDeleteDocumentOutput(StrictToolModel):
    """Output schema for document index deletion."""

    deleted: bool
    target: str


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class KnowledgeStatusTool(BaseTool[KnowledgeStatusInput, KnowledgeStatusOutput]):
    """Read-only status summary of the local personal knowledge index."""

    def __init__(self, service: KnowledgeService) -> None:
        self._service = service

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="knowledge_status",
            description="Return counts, tracked roots, and format breakdown of the local index.",
            category=ToolCategory.KNOWLEDGE,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=15.0,
        )

    @property
    def input_model(self) -> type[KnowledgeStatusInput]:
        return KnowledgeStatusInput

    @property
    def output_model(self) -> type[KnowledgeStatusOutput]:
        return KnowledgeStatusOutput

    async def execute(self, params: KnowledgeStatusInput) -> KnowledgeStatusOutput:
        _ = params
        try:
            stats = await self._service.get_stats()
        except KnowledgeError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return KnowledgeStatusOutput(stats=stats)


class KnowledgeListDocumentsTool(
    BaseTool[KnowledgeListDocumentsInput, KnowledgeListDocumentsOutput]
):
    """List indexed personal documents with metadata and chunk counts."""

    def __init__(self, service: KnowledgeService) -> None:
        self._service = service

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="knowledge_list_documents",
            description="List indexed personal documents with format, path, and chunk metadata.",
            category=ToolCategory.KNOWLEDGE,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=15.0,
        )

    @property
    def input_model(self) -> type[KnowledgeListDocumentsInput]:
        return KnowledgeListDocumentsInput

    @property
    def output_model(self) -> type[KnowledgeListDocumentsOutput]:
        return KnowledgeListDocumentsOutput

    async def execute(self, params: KnowledgeListDocumentsInput) -> KnowledgeListDocumentsOutput:
        try:
            docs = await self._service.list_documents(
                root_path=params.root_path,
                format_kind=params.format_kind,
                limit=params.limit,
            )
        except KnowledgeError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return KnowledgeListDocumentsOutput(documents=docs, count=len(docs))


class KnowledgeSearchTool(BaseTool[KnowledgeSearchInput, KnowledgeSearchOutput]):
    """Run hybrid BM25 + semantic search over indexed personal documents."""

    def __init__(self, service: KnowledgeService) -> None:
        self._service = service

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="knowledge_search",
            description=(
                "Search indexed personal documents using keyword, semantic, or hybrid "
                "ranking and return supporting file paths and exact location labels."
            ),
            category=ToolCategory.KNOWLEDGE,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=20.0,
            max_output_chars=48000,
        )

    @property
    def input_model(self) -> type[KnowledgeSearchInput]:
        return KnowledgeSearchInput

    @property
    def output_model(self) -> type[KnowledgeSearchOutput]:
        return KnowledgeSearchOutput

    async def execute(self, params: KnowledgeSearchInput) -> KnowledgeSearchOutput:
        try:
            hits = await self._service.search(
                params.query,
                top_k=params.top_k,
                mode=params.mode,
                format_kind=params.format_kind,
                path_prefix=params.path_prefix,
            )
        except KnowledgeError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return KnowledgeSearchOutput(
            query=params.query,
            mode=params.mode,
            hits=hits,
            count=len(hits),
        )


class KnowledgeAskTool(BaseTool[KnowledgeAskInput, KnowledgeAskOutput]):
    """Answer questions grounded in indexed personal documents with verified citations."""

    def __init__(self, service: KnowledgeService) -> None:
        self._service = service

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="knowledge_ask",
            description=(
                "Answer a question strictly from indexed personal documents with verified "
                "source file paths and page/sheet/section/line citations."
            ),
            category=ToolCategory.KNOWLEDGE,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=False,
            timeout_seconds=45.0,
            max_output_chars=48000,
        )

    @property
    def input_model(self) -> type[KnowledgeAskInput]:
        return KnowledgeAskInput

    @property
    def output_model(self) -> type[KnowledgeAskOutput]:
        return KnowledgeAskOutput

    async def execute(self, params: KnowledgeAskInput) -> KnowledgeAskOutput:
        try:
            answer = await self._service.ask(
                params.question,
                top_k=params.top_k,
                mode=params.mode,
                format_kind=params.format_kind,
                path_prefix=params.path_prefix,
                use_llm_synthesis=params.use_llm_synthesis,
            )
        except KnowledgeError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return KnowledgeAskOutput(result=answer)


class KnowledgeSummarizeDocumentTool(
    BaseTool[KnowledgeSummarizeDocumentInput, KnowledgeSummarizeDocumentOutput]
):
    """Produce a grounded, location-cited summary of an indexed personal document."""

    def __init__(self, service: KnowledgeService) -> None:
        self._service = service

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="knowledge_summarize_document",
            description="Summarize an indexed personal document with verified location citations.",
            category=ToolCategory.KNOWLEDGE,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=False,
            timeout_seconds=45.0,
            max_output_chars=48000,
        )

    @property
    def input_model(self) -> type[KnowledgeSummarizeDocumentInput]:
        return KnowledgeSummarizeDocumentInput

    @property
    def output_model(self) -> type[KnowledgeSummarizeDocumentOutput]:
        return KnowledgeSummarizeDocumentOutput

    async def execute(
        self,
        params: KnowledgeSummarizeDocumentInput,
    ) -> KnowledgeSummarizeDocumentOutput:
        try:
            summary = await self._service.summarize_document(
                params.document,
                focus=params.focus,
                max_points=params.max_points,
                use_llm_synthesis=params.use_llm_synthesis,
            )
        except KnowledgeError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return KnowledgeSummarizeDocumentOutput(result=summary)


class KnowledgeCompareDocumentsTool(
    BaseTool[KnowledgeCompareDocumentsInput, KnowledgeCompareDocumentsOutput]
):
    """Compare two to five indexed personal documents with verified citations."""

    def __init__(self, service: KnowledgeService) -> None:
        self._service = service

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="knowledge_compare_documents",
            description=(
                "Compare 2 to 5 indexed personal documents to highlight shared topics, "
                "differences, and supporting source citations."
            ),
            category=ToolCategory.KNOWLEDGE,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=False,
            timeout_seconds=45.0,
            max_output_chars=48000,
        )

    @property
    def input_model(self) -> type[KnowledgeCompareDocumentsInput]:
        return KnowledgeCompareDocumentsInput

    @property
    def output_model(self) -> type[KnowledgeCompareDocumentsOutput]:
        return KnowledgeCompareDocumentsOutput

    async def execute(
        self,
        params: KnowledgeCompareDocumentsInput,
    ) -> KnowledgeCompareDocumentsOutput:
        try:
            comparison = await self._service.compare_documents(
                params.documents,
                focus=params.focus,
                use_llm_synthesis=params.use_llm_synthesis,
            )
        except KnowledgeError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return KnowledgeCompareDocumentsOutput(result=comparison)


class KnowledgeIndexDirectoryTool(
    BaseTool[KnowledgeIndexDirectoryInput, KnowledgeIndexDirectoryOutput]
):
    """Index supported files inside a user-approved directory into SQLite + FTS5."""

    def __init__(self, service: KnowledgeService) -> None:
        self._service = service

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="knowledge_index_directory",
            description=(
                "Discover, extract, chunk, embed, and index supported documents inside "
                "an approved directory into AURA's local knowledge store (approval-gated)."
            ),
            category=ToolCategory.KNOWLEDGE,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=120.0,
        )

    @property
    def input_model(self) -> type[KnowledgeIndexDirectoryInput]:
        return KnowledgeIndexDirectoryInput

    @property
    def output_model(self) -> type[KnowledgeIndexDirectoryOutput]:
        return KnowledgeIndexDirectoryOutput

    async def execute(
        self,
        params: KnowledgeIndexDirectoryInput,
    ) -> KnowledgeIndexDirectoryOutput:
        try:
            report = await self._service.index_directory(
                params.directory,
                recursive=params.recursive,
                force_reindex=params.force_reindex,
                prune_missing=params.prune_missing,
            )
        except KnowledgeError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return KnowledgeIndexDirectoryOutput(report=report)


class KnowledgeRefreshIndexTool(BaseTool[KnowledgeRefreshIndexInput, KnowledgeRefreshIndexOutput]):
    """Incrementally re-index modified files and prune deleted files from the local index."""

    def __init__(self, service: KnowledgeService) -> None:
        self._service = service

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="knowledge_refresh_index",
            description=(
                "Incrementally refresh indexed approved directories, updating changed "
                "files and pruning deleted ones from AURA's local index (approval-gated)."
            ),
            category=ToolCategory.KNOWLEDGE,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=120.0,
        )

    @property
    def input_model(self) -> type[KnowledgeRefreshIndexInput]:
        return KnowledgeRefreshIndexInput

    @property
    def output_model(self) -> type[KnowledgeRefreshIndexOutput]:
        return KnowledgeRefreshIndexOutput

    async def execute(
        self,
        params: KnowledgeRefreshIndexInput,
    ) -> KnowledgeRefreshIndexOutput:
        try:
            reports = await self._service.refresh_index(
                directory=params.directory,
                force_reindex=params.force_reindex,
            )
        except KnowledgeError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return KnowledgeRefreshIndexOutput(
            reports=reports,
            total_added=sum(r.added for r in reports),
            total_updated=sum(r.updated for r in reports),
            total_removed=sum(r.removed for r in reports),
        )


class KnowledgeDeleteDocumentTool(
    BaseTool[KnowledgeDeleteDocumentInput, KnowledgeDeleteDocumentOutput]
):
    """Remove a document and its chunks from the local knowledge index (files on disk untouched)."""

    def __init__(self, service: KnowledgeService) -> None:
        self._service = service

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="knowledge_delete_document",
            description=(
                "Delete a document and its chunks from AURA's local SQLite knowledge "
                "index without modifying or deleting the source file on disk (approval-gated)."
            ),
            category=ToolCategory.KNOWLEDGE,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def input_model(self) -> type[KnowledgeDeleteDocumentInput]:
        return KnowledgeDeleteDocumentInput

    @property
    def output_model(self) -> type[KnowledgeDeleteDocumentOutput]:
        return KnowledgeDeleteDocumentOutput

    async def execute(
        self,
        params: KnowledgeDeleteDocumentInput,
    ) -> KnowledgeDeleteDocumentOutput:
        if not params.document_id and not params.file_path:
            raise ToolExecutionError("Provide either document_id or file_path to delete.")
        try:
            deleted = await self._service.delete_document(
                document_id=params.document_id,
                file_path=params.file_path,
            )
        except KnowledgeError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return KnowledgeDeleteDocumentOutput(
            deleted=deleted,
            target=params.document_id or str(params.file_path),
        )


def create_knowledge_tools(
    service: KnowledgeService,
) -> tuple[BaseTool[StrictToolModel, StrictToolModel], ...]:
    """Build all 9 controlled Phase 9 personal knowledge management tools."""
    return (
        KnowledgeStatusTool(service),
        KnowledgeListDocumentsTool(service),
        KnowledgeSearchTool(service),
        KnowledgeAskTool(service),
        KnowledgeSummarizeDocumentTool(service),
        KnowledgeCompareDocumentsTool(service),
        KnowledgeIndexDirectoryTool(service),
        KnowledgeRefreshIndexTool(service),
        KnowledgeDeleteDocumentTool(service),
    )
