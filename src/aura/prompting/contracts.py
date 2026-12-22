"""Typed contracts for prompt templates, versions, adapters, and context provenance."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ResponseMode(StrEnum):
    """Adaptive response styles supported by AURA's master behavioral prompt."""

    DIRECT_ANSWER = "direct_answer"
    TEACHING = "teaching"
    TECHNICAL = "technical"
    CODING_COACH = "coding_coach"
    DEBUGGING = "debugging"
    PROJECT_ENGINEER = "project_engineer"
    RESEARCH = "research"
    PLANNING = "planning"


class ContextBlockKind(StrEnum):
    """Strict trust-boundary categories separating instructions from untrusted data."""

    SYSTEM_INSTRUCTIONS = "system_instructions"
    APPLICATION_POLICY = "application_policy"
    USER_PROFILE = "user_profile"
    PROJECT_CONTEXT = "project_context"
    RETRIEVED_MEMORY = "retrieved_memory"
    SESSION_SUMMARY = "session_summary"
    AVAILABLE_TOOLS = "available_tools"
    EXTERNAL_CONTENT = "external_content"
    TOOL_RESULT = "tool_result"
    USER_REQUEST = "user_request"


class ContextProvenance(BaseModel):
    """Provenance metadata attached to retrieved profile, project, or memory data."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source_type: str = Field(min_length=1, max_length=80)
    source_id: str = Field(min_length=1, max_length=200)
    retrieved_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    relevance_score: float = Field(default=1.0, ge=0.0, le=1.0)
    last_verified_at: str | None = Field(default=None, max_length=40)
    user_confirmed: bool = False


class PromptFragment(BaseModel):
    """Reusable behavioral instruction fragment kept separate from dynamic user data."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    fragment_id: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=4000)
    priority: int = Field(default=50, ge=1, le=100)
    enabled: bool = True

    @field_validator("fragment_id", "title", "content")
    @classmethod
    def _strip_non_empty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Prompt fragment fields must not be blank.")
        return cleaned


class PromptTemplate(BaseModel):
    """Validated master prompt template loaded from version-controlled storage."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt_id: str = Field(min_length=1, max_length=80)
    version: str = Field(min_length=1, max_length=40)
    description: str = Field(default="", max_length=400)
    content: str = Field(min_length=1)
    content_sha256: str = Field(min_length=64, max_length=64)
    compatible_families: tuple[str, ...] = ("ollama",)
    source_path: str | None = None


class PromptVersionRecord(BaseModel):
    """Immutable version metadata tracked by PromptVersionManager."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt_id: str = Field(min_length=1, max_length=80)
    version: str = Field(min_length=1, max_length=40)
    description: str = Field(default="", max_length=400)
    content: str = Field(min_length=1)
    content_sha256: str = Field(min_length=64, max_length=64)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    is_active: bool = False
    compatible_families: tuple[str, ...] = ("ollama",)
    change_note: str = Field(default="", max_length=400)


class PromptVersionDiff(BaseModel):
    """Structured comparison between two stored prompt versions."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt_id: str
    from_version: str
    to_version: str
    from_sha256: str
    to_sha256: str
    changed: bool
    unified_diff: str


class ModelPromptAdaptation(BaseModel):
    """Optional formatting/output hint for a specific Ollama model family."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    adapter_id: str = Field(min_length=1, max_length=80)
    model_family_prefix: str = Field(min_length=1, max_length=80)
    formatting_guidance: str = Field(default="", max_length=1200)
    structured_output_hint: str = Field(default="", max_length=800)
    enabled: bool = False
    rationale: str = Field(default="", max_length=300)


class AssembledSystemPrompt(BaseModel):
    """Final stable system-prompt assembly ready for ContextBuilder."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    prompt_id: str
    version: str
    content_sha256: str
    system_text: str
    used_fallback: bool = False
    applied_fragments: tuple[str, ...] = ()
    applied_adapter_id: str | None = None
    response_mode: ResponseMode | None = None
