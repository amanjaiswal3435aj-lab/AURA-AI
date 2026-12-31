"""Contracts, taxonomy, provenance, retention, and exceptions for Phase 10 Memory."""

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


class MemoryError(Exception):
    """Base exception for Phase 10 advanced memory operations."""


class MemoryNotFoundError(MemoryError):
    """Raised when a requested memory record does not exist."""


class UnauthorizedMemoryUpdateError(MemoryError):
    """Raised when an untrusted or insufficiently privileged caller attempts a memory mutation."""


class MemoryValidationError(MemoryError):
    """Raised when a memory payload violates schema, epistemic, or retention constraints."""


class MemoryCategory(StrEnum):
    """Seven structured memory categories for controlled personalization."""

    WORKING = "working"
    CONVERSATION = "conversation"
    EPISODIC = "episodic"
    SEMANTIC = "semantic"
    PREFERENCE = "preference"
    PROCEDURAL = "procedural"
    PROJECT = "project"


class MemoryOrigin(StrEnum):
    """Epistemic origin distinguishing explicit facts from inferences and temporary context."""

    EXPLICIT_USER = "explicit_user"
    INFERRED = "inferred"
    TEMPORARY_CONTEXT = "temporary_context"
    SYSTEM_ACTIVITY = "system_activity"
    IMPORTED = "imported"


class MemoryApprovalStatus(StrEnum):
    """Review lifecycle state guarding promotion into permanent personalization."""

    APPROVED = "approved"
    PENDING_REVIEW = "pending_review"
    REJECTED = "rejected"
    EXPIRED = "expired"


class MemoryWriteAuthority(StrEnum):
    """Caller privilege level controlling what memory mutations are permitted."""

    USER_DIRECT = "user_direct"
    USER_APPROVED = "user_approved"
    AGENT_PROPOSAL = "agent_proposal"
    SYSTEM_WORKING = "system_working"
    UNTRUSTED = "untrusted"


class MemoryRetentionPolicy(BaseModel):
    """Retention and epistemic safety thresholds for memory categories."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    working_ttl_hours: int = Field(default=24, ge=1, le=168)
    conversation_ttl_days: int | None = Field(default=90, ge=1, le=3650)
    episodic_ttl_days: int | None = Field(default=180, ge=1, le=3650)
    semantic_ttl_days: int | None = Field(default=None, ge=1, le=3650)
    preference_ttl_days: int | None = Field(default=None, ge=1, le=3650)
    procedural_ttl_days: int | None = Field(default=None, ge=1, le=3650)
    project_ttl_days: int | None = Field(default=365, ge=1, le=3650)
    pending_review_ttl_days: int = Field(default=30, ge=1, le=365)
    min_auto_confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    duplicate_similarity_threshold: float = Field(default=0.82, ge=0.5, le=1.0)


class MemoryConfig(BaseModel):
    """Runtime configuration for Phase 10 MemoryService."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    retention: MemoryRetentionPolicy = Field(default_factory=MemoryRetentionPolicy)
    default_retrieval_limit: int = Field(default=8, ge=1, le=100)
    max_export_items: int = Field(default=5000, ge=1, le=50000)
    enable_auto_expiration: bool = True


class MemoryProvenance(BaseModel):
    """Source and provenance metadata attached to every persisted memory."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_type: str = Field(default="user_input", min_length=1, max_length=64)
    source_id: str | None = Field(default=None, max_length=128)
    conversation_id: str | None = Field(default=None, max_length=64)
    session_id: str | None = Field(default=None, max_length=64)
    details: dict[str, Any] = Field(default_factory=dict)

    @field_validator("source_type")
    @classmethod
    def _clean_source_type(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("source_type must not be blank.")
        return cleaned


class MemoryWriteRequest(BaseModel):
    """Validated request to create or propose a memory record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    category: MemoryCategory
    title: str = Field(min_length=1, max_length=240)
    content: str = Field(min_length=1, max_length=8000)
    origin: MemoryOrigin = MemoryOrigin.EXPLICIT_USER
    authority: MemoryWriteAuthority = MemoryWriteAuthority.USER_DIRECT
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    uncertainty_note: str | None = Field(default=None, max_length=500)
    importance: float = Field(default=0.5, ge=0.0, le=1.0)
    provenance: MemoryProvenance = Field(default_factory=MemoryProvenance)
    tags: tuple[str, ...] = ()
    session_id: str | None = Field(default=None, max_length=64)
    project_key: str | None = Field(default=None, max_length=128)
    summary: str | None = Field(default=None, max_length=1000)
    expires_at: datetime | None = None
    allow_duplicate: bool = False

    @field_validator("title", "content")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank.")
        return cleaned

    @field_validator("tags")
    @classmethod
    def _normalize_tags(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        seen: list[str] = []
        for raw in value:
            tag = " ".join(raw.strip().lower().split())
            if tag and tag not in seen:
                seen.append(tag[:48])
        return tuple(seen)

    @field_validator("expires_at")
    @classmethod
    def _require_aware_expiry(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("expires_at must be timezone-aware.")
        return value.astimezone(UTC)


class MemoryUpdateRequest(BaseModel):
    """Validated user-authorized update to an existing memory record."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    authority: MemoryWriteAuthority = MemoryWriteAuthority.USER_DIRECT
    category: MemoryCategory | None = None
    title: str | None = Field(default=None, min_length=1, max_length=240)
    content: str | None = Field(default=None, min_length=1, max_length=8000)
    summary: str | None = Field(default=None, max_length=1000)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    uncertainty_note: str | None = Field(default=None, max_length=500)
    clear_uncertainty_note: bool = False
    importance: float | None = Field(default=None, ge=0.0, le=1.0)
    tags: tuple[str, ...] | None = None
    project_key: str | None = Field(default=None, max_length=128)
    expires_at: datetime | None = None
    clear_expires_at: bool = False
    reviewed_by: str = Field(default="user", min_length=1, max_length=64)

    @field_validator("title", "content")
    @classmethod
    def _strip_optional_non_blank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank.")
        return cleaned

    @field_validator("expires_at")
    @classmethod
    def _require_aware_expiry(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("expires_at must be timezone-aware.")
        return value.astimezone(UTC)


class MemoryRecord(BaseModel):
    """Immutable persisted memory item with provenance, confidence, and retention state."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    memory_id: str
    category: MemoryCategory
    title: str
    content: str
    summary: str | None = None
    normalized_fingerprint: str
    origin: MemoryOrigin
    approval_status: MemoryApprovalStatus
    confidence: float = Field(ge=0.0, le=1.0)
    uncertainty_note: str | None = None
    importance: float = Field(ge=0.0, le=1.0)
    provenance: MemoryProvenance
    tags: tuple[str, ...] = ()
    session_id: str | None = None
    project_key: str | None = None
    access_count: int = Field(default=0, ge=0)
    created_at: datetime
    updated_at: datetime
    last_accessed_at: datetime | None = None
    expires_at: datetime | None = None
    reviewed_at: datetime | None = None
    reviewed_by: str | None = None


class MemoryDuplicateMatch(BaseModel):
    """Duplicate or near-duplicate candidate found during write screening."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    existing_record: MemoryRecord
    similarity: float = Field(ge=0.0, le=1.0)
    exact_match: bool


class MemoryWriteResult(BaseModel):
    """Outcome of creating or proposing a memory entry."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record: MemoryRecord
    created: bool
    deduplicated: bool = False
    duplicate_of_id: str | None = None
    requires_user_review: bool = False
    notice: str = ""


class MemorySearchHit(BaseModel):
    """Ranked memory retrieval result with transparent score breakdown."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    record: MemoryRecord
    score: float
    relevance_score: float
    importance_score: float
    recency_score: float
    confidence_score: float
    matched_terms: tuple[str, ...] = ()


class MemorySummaryResult(BaseModel):
    """Deterministic summary over a scoped set of memories."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    scope_label: str
    item_count: int
    approved_count: int
    pending_count: int
    category_counts: dict[str, int]
    summary_text: str
    highlights: tuple[str, ...] = ()


class MemoryStats(BaseModel):
    """Aggregate memory counts across categories and review statuses."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    total_count: int
    approved_count: int
    pending_review_count: int
    rejected_count: int
    expired_count: int
    counts_by_category: dict[str, int]
