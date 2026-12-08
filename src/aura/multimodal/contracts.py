"""Strict immutable contracts for Phase 14 multimodal intelligence."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ImageSourceKind(StrEnum):
    """Origin of a visual input submitted for multimodal analysis."""

    LOCAL_FILE = "local_file"
    SCREENSHOT = "screenshot"
    PDF_PAGE = "pdf_page"
    APP_WINDOW = "app_window"
    IN_MEMORY_BYTES = "in_memory_bytes"


class VisualTaskKind(StrEnum):
    """Supported Phase 14 visual reasoning tasks."""

    IMAGE_ANALYSIS = "image_analysis"
    SCREENSHOT_UNDERSTANDING = "screenshot_understanding"
    VISUAL_QA = "visual_qa"
    PDF_PAGE_ANALYSIS = "pdf_page_analysis"
    UI_UNDERSTANDING = "ui_understanding"
    VOICE_IMAGE_WORKFLOW = "voice_image_workflow"


class ImagePrivacyLevel(StrEnum):
    """Privacy classification controlling whether an image may leave the local host."""

    PUBLIC = "public"
    PERSONAL = "personal"
    SENSITIVE_SCREEN = "sensitive_screen"
    RESTRICTED = "restricted"


class ProviderLocality(StrEnum):
    """Execution locality for a multimodal vision provider."""

    LOCAL = "local"
    CLOUD = "cloud"


class MultimodalConfig(BaseModel):
    """Validated runtime bounds and privacy defaults for Phase 14 multimodal services."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_image_bytes: int = Field(default=10 * 1024 * 1024, ge=1024, le=50 * 1024 * 1024)
    max_image_dimension: int = Field(default=8192, ge=64, le=16384)
    allow_cloud_vision: bool = False
    allow_cloud_for_screenshots: bool = False
    require_screenshot_authorization: bool = True
    require_approval_for_fix_actions: bool = True
    max_audit_entries: int = Field(default=500, ge=20, le=10000)


class ImageInputRecord(BaseModel):
    """Validated, provenance-tracked visual input (never exposes raw image bytes in logs)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    image_id: str = Field(min_length=1, max_length=128)
    source_kind: ImageSourceKind
    mime_type: str = Field(min_length=5, max_length=64)
    size_bytes: int = Field(ge=1)
    width: int | None = Field(default=None, ge=1)
    height: int | None = Field(default=None, ge=1)
    sha256_digest: str = Field(min_length=64, max_length=64)
    privacy_level: ImagePrivacyLevel = ImagePrivacyLevel.PERSONAL
    source_label: str = Field(default="", max_length=512)
    page_number: int | None = Field(default=None, ge=1)
    window_title: str | None = Field(default=None, max_length=256)
    authorized: bool = False
    captured_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class VisionProviderSpec(BaseModel):
    """Metadata describing a registered multimodal provider and its locality."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider_id: str = Field(min_length=1, max_length=64)
    model_name: str = Field(min_length=1, max_length=128)
    locality: ProviderLocality
    supported_mime_types: tuple[str, ...] = (
        "image/png",
        "image/jpeg",
        "image/webp",
        "image/bmp",
    )
    max_image_bytes: int = Field(default=10 * 1024 * 1024, ge=1024)
    supports_ui_understanding: bool = True
    supports_pdf_pages: bool = True
    priority: int = Field(default=10, ge=1, le=100)


class DetectedUiElement(BaseModel):
    """Structured UI element recognized on an application screenshot."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    role: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=256)
    state: str = Field(default="visible", max_length=64)
    bounds: tuple[int, int, int, int] | None = None


class DetectedErrorFinding(BaseModel):
    """Error or warning identified from a screenshot, UI dialog, or PDF page."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    error_type: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=1000)
    explanation: str = Field(min_length=1, max_length=2000)
    source_context: str = Field(default="", max_length=256)
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)


class ProposedFixAction(BaseModel):
    """Candidate remediation proposed after visual diagnosis; never executed without approval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    action_id: str = Field(min_length=1, max_length=128)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=1000)
    tool_name: str | None = Field(default=None, max_length=64)
    tool_arguments: dict[str, Any] = Field(default_factory=dict)
    requires_approval: bool = True
    approved: bool = False
    executed: bool = False


class VisionAnalysisRequest(BaseModel):
    """Validated multimodal analysis request linking prompt, task kind, and image scope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str = Field(min_length=1, max_length=128)
    task_kind: VisualTaskKind
    prompt: str = Field(min_length=1, max_length=4000)
    image: ImageInputRecord
    voice_transcript: str | None = Field(default=None, max_length=2000)
    prefer_local: bool = True
    allow_cloud_override: bool = False


class VisionAnalysisResult(BaseModel):
    """Verifiable structured result produced by a multimodal provider and privacy guard."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request_id: str
    task_kind: VisualTaskKind
    provider_id: str
    model_name: str
    provider_locality: ProviderLocality
    image_digest: str
    input_scope: str
    answer: str
    spoken_summary: str = ""
    ui_elements: tuple[DetectedUiElement, ...] = ()
    error_findings: tuple[DetectedErrorFinding, ...] = ()
    proposed_fixes: tuple[ProposedFixAction, ...] = ()
    privacy_notes: tuple[str, ...] = ()
    metadata: dict[str, Any] = Field(default_factory=dict)
    completed_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class MultimodalAuditEntry(BaseModel):
    """Redacted audit entry tracking visual input validation, routing, and fix approval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    audit_id: str = Field(min_length=1, max_length=128)
    task_kind: VisualTaskKind
    source_kind: ImageSourceKind
    image_digest: str = Field(default="", max_length=64)
    provider_id: str = Field(default="none", max_length=64)
    outcome: str = Field(min_length=1, max_length=64)
    detail: str = Field(default="", max_length=512)
    timestamp: datetime = Field(default_factory=lambda: datetime.now(UTC))
