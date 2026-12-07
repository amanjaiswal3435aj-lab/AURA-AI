"""Phase 9 Personal Knowledge Management (PKM) subsystem for local RAG and document search."""

from aura.knowledge.chunker import chunk_extracted_document
from aura.knowledge.contracts import (
    UNTRUSTED_DOCUMENT_NOTICE,
    ChunkLocator,
    DocumentChunk,
    DocumentComparison,
    DocumentFormat,
    DocumentMetadata,
    DocumentSection,
    DocumentSummary,
    ExtractedDocument,
    GroundedAnswer,
    IndexReport,
    IndexStats,
    KnowledgeCitation,
    KnowledgeConfig,
    KnowledgeError,
    KnowledgeExtractionError,
    KnowledgeSearchError,
    KnowledgeStorageError,
    SearchHit,
    SearchMode,
)
from aura.knowledge.discovery import (
    SUPPORTED_EXTENSIONS,
    DiscoveredFile,
    classify_document_format,
    discover_supported_files,
    is_secret_filename,
)
from aura.knowledge.embeddings import (
    EmbeddingProvider,
    HashedEmbeddingProvider,
    OllamaEmbeddingProvider,
    cosine_similarity,
)
from aura.knowledge.extractors import (
    ImageTextExtractor,
    OllamaVisionImageExtractor,
    extract_document,
)
from aura.knowledge.retrieval import HybridRetriever, fuse_search_hits
from aura.knowledge.service import KnowledgeService
from aura.knowledge.store import KnowledgeStore
from aura.knowledge.untrusted import (
    detect_document_injection_signals,
    fence_untrusted_document_content,
    sanitize_document_text,
)

__all__ = [
    "ChunkLocator",
    "DiscoveredFile",
    "DocumentChunk",
    "DocumentComparison",
    "DocumentFormat",
    "DocumentMetadata",
    "DocumentSection",
    "DocumentSummary",
    "EmbeddingProvider",
    "ExtractedDocument",
    "GroundedAnswer",
    "HashedEmbeddingProvider",
    "HybridRetriever",
    "ImageTextExtractor",
    "IndexReport",
    "IndexStats",
    "KnowledgeCitation",
    "KnowledgeConfig",
    "KnowledgeError",
    "KnowledgeExtractionError",
    "KnowledgeSearchError",
    "KnowledgeService",
    "KnowledgeStorageError",
    "KnowledgeStore",
    "OllamaEmbeddingProvider",
    "OllamaVisionImageExtractor",
    "SUPPORTED_EXTENSIONS",
    "SearchHit",
    "SearchMode",
    "UNTRUSTED_DOCUMENT_NOTICE",
    "chunk_extracted_document",
    "classify_document_format",
    "cosine_similarity",
    "detect_document_injection_signals",
    "discover_supported_files",
    "extract_document",
    "fence_untrusted_document_content",
    "fuse_search_hits",
    "is_secret_filename",
    "sanitize_document_text",
]
