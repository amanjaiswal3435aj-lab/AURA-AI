"""Privacy-aware agent tools for Phase 14 multimodal intelligence."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from aura.multimodal.contracts import (
    ImageSourceKind,
    ProposedFixAction,
    VisionAnalysisResult,
    VisualTaskKind,
)
from aura.multimodal.engine import MultimodalEngine
from aura.multimodal.pdf_vision import analyze_pdf_page_file
from aura.multimodal.privacy import (
    MultimodalInputError,
    MultimodalPrivacyError,
    load_approved_image_file,
)
from aura.multimodal.providers import MultimodalProviderError
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
    is_current_execution_approved,
)
from aura.tools.path_security import PathSecurityError


class MultimodalToolOutput(StrictToolModel):
    """Verifiable structured output returned by Phase 14 multimodal tools."""

    task_kind: str
    allowed: bool
    status: str
    provider_id: str = "none"
    provider_locality: str = "local"
    input_scope: str = ""
    image_digest: str = ""
    answer: str = ""
    spoken_summary: str = ""
    error_count: int = Field(default=0, ge=0)
    proposed_fix_ids: tuple[str, ...] = ()
    privacy_notes: tuple[str, ...] = ()
    data: dict[str, Any] = Field(default_factory=dict)


class AnalyzeImageInput(StrictToolModel):
    """Input for analyzing an approved local image file (read-only)."""

    file_path: str = Field(min_length=1, max_length=500)
    prompt: str = Field(min_length=1, max_length=2000)
    prefer_local: bool = True


class AnalyzeScreenshotInput(StrictToolModel):
    """Input for analyzing an explicitly approved screenshot or app window."""

    prompt: str = Field(min_length=1, max_length=2000)
    screenshot_path: str | None = Field(default=None, max_length=500)
    window_title: str | None = Field(default=None, max_length=256)
    prefer_local: bool = True


class AnalyzePdfPageInput(StrictToolModel):
    """Input for extracting and analyzing a raster image from an approved PDF page."""

    pdf_path: str = Field(min_length=1, max_length=500)
    page_number: int = Field(default=1, ge=1, le=5000)
    prompt: str = Field(min_length=1, max_length=2000)
    prefer_local: bool = True


class VoiceImageWorkflowInput(StrictToolModel):
    """Input for a combined voice-transcript plus visual-input workflow."""

    voice_transcript: str = Field(min_length=1, max_length=2000)
    file_path: str = Field(min_length=1, max_length=500)
    is_screenshot: bool = True
    window_title: str | None = Field(default=None, max_length=256)
    prefer_local: bool = True


class ApproveMultimodalFixInput(StrictToolModel):
    """Input for recording approval on a proposed fix after visual error diagnosis."""

    action_id: str = Field(min_length=1, max_length=128)


def _result_to_output(res: VisionAnalysisResult) -> MultimodalToolOutput:
    return MultimodalToolOutput(
        task_kind=res.task_kind.value,
        allowed=True,
        status="analyzed",
        provider_id=res.provider_id,
        provider_locality=res.provider_locality.value,
        input_scope=res.input_scope,
        image_digest=res.image_digest,
        answer=res.answer,
        spoken_summary=res.spoken_summary,
        error_count=len(res.error_findings),
        proposed_fix_ids=tuple(fix.action_id for fix in res.proposed_fixes),
        privacy_notes=res.privacy_notes,
        data={
            "ui_elements": [el.model_dump() for el in res.ui_elements],
            "error_findings": [ef.model_dump() for ef in res.error_findings],
            "proposed_fixes": [pf.model_dump() for pf in res.proposed_fixes],
        },
    )


class _MultimodalToolBase:
    """Shared structural implementation of Tool for Phase 14 multimodal operations."""

    def __init__(
        self,
        engine: MultimodalEngine,
        approved_directories: Sequence[Path],
        metadata: ToolMetadata,
        input_cls: type[BaseModel],
    ) -> None:
        self._engine = engine
        self._approved_directories = tuple(approved_directories)
        self._metadata = metadata
        self._input_cls = input_cls

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[BaseModel]:
        return self._input_cls

    @property
    def output_model(self) -> type[BaseModel]:
        return MultimodalToolOutput


class MultimodalAnalyzeImageTool(_MultimodalToolBase):
    def __init__(
        self,
        engine: MultimodalEngine,
        approved_directories: Sequence[Path],
    ) -> None:
        super().__init__(
            engine,
            approved_directories,
            ToolMetadata(
                name="multimodal_analyze_image",
                description="Analyze an image inside approved directories for visual QA.",
                category=ToolCategory.KNOWLEDGE,
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
                retryable=False,
            ),
            AnalyzeImageInput,
        )

    async def execute(self, params: AnalyzeImageInput) -> MultimodalToolOutput:
        try:
            res = await self._engine.analyze_image_file(
                params.file_path,
                prompt=params.prompt,
                task_kind=VisualTaskKind.VISUAL_QA,
                prefer_local=params.prefer_local,
            )
            return _result_to_output(res)
        except (PathSecurityError, MultimodalPrivacyError, MultimodalInputError) as exc:
            return MultimodalToolOutput(
                task_kind=VisualTaskKind.VISUAL_QA.value,
                allowed=False,
                status="denied",
                answer=str(exc),
            )
        except MultimodalProviderError as exc:
            return MultimodalToolOutput(
                task_kind=VisualTaskKind.VISUAL_QA.value,
                allowed=True,
                status="provider_unavailable",
                answer=str(exc),
            )


class MultimodalAnalyzeScreenshotTool(_MultimodalToolBase):
    def __init__(
        self,
        engine: MultimodalEngine,
        approved_directories: Sequence[Path],
    ) -> None:
        super().__init__(
            engine,
            approved_directories,
            ToolMetadata(
                name="multimodal_analyze_screenshot",
                description="Analyze an authorized screenshot or app window for UI/errors.",
                category=ToolCategory.SYSTEM,
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
                retryable=False,
            ),
            AnalyzeScreenshotInput,
        )

    async def execute(self, params: AnalyzeScreenshotInput) -> MultimodalToolOutput:
        try:
            authorized = is_current_execution_approved()
            if self._engine.config.require_screenshot_authorization and not authorized:
                res = await self._engine.analyze_screenshot(
                    prompt=params.prompt,
                    authorized=False,
                    screenshot_bytes=None,
                    window_title=params.window_title,
                    task_kind=VisualTaskKind.UI_UNDERSTANDING,
                    prefer_local=params.prefer_local,
                )
                return _result_to_output(res)
            raw_bytes: bytes | None = None
            if params.screenshot_path:
                _, raw_bytes = load_approved_image_file(
                    params.screenshot_path,
                    approved_directories=self._approved_directories,
                    config=self._engine.config,
                    source_kind=ImageSourceKind.SCREENSHOT,
                )
            res = await self._engine.analyze_screenshot(
                prompt=params.prompt,
                authorized=authorized,
                screenshot_bytes=raw_bytes,
                window_title=params.window_title,
                task_kind=VisualTaskKind.UI_UNDERSTANDING,
                prefer_local=params.prefer_local,
            )
            return _result_to_output(res)
        except (PathSecurityError, MultimodalPrivacyError, MultimodalInputError) as exc:
            return MultimodalToolOutput(
                task_kind=VisualTaskKind.UI_UNDERSTANDING.value,
                allowed=False,
                status="denied",
                answer=str(exc),
            )
        except MultimodalProviderError as exc:
            return MultimodalToolOutput(
                task_kind=VisualTaskKind.UI_UNDERSTANDING.value,
                allowed=True,
                status="provider_unavailable",
                answer=str(exc),
            )


class MultimodalAnalyzePdfPageTool(_MultimodalToolBase):
    def __init__(
        self,
        engine: MultimodalEngine,
        approved_directories: Sequence[Path],
    ) -> None:
        super().__init__(
            engine,
            approved_directories,
            ToolMetadata(
                name="multimodal_analyze_pdf_page",
                description="Extract and analyze a raster image from an approved PDF page.",
                category=ToolCategory.KNOWLEDGE,
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
                retryable=False,
            ),
            AnalyzePdfPageInput,
        )

    async def execute(self, params: AnalyzePdfPageInput) -> MultimodalToolOutput:
        try:
            res = await analyze_pdf_page_file(
                self._engine,
                params.pdf_path,
                params.page_number,
                prompt=params.prompt,
                approved_directories=self._approved_directories,
                prefer_local=params.prefer_local,
            )
            return _result_to_output(res)
        except (PathSecurityError, MultimodalPrivacyError, MultimodalInputError) as exc:
            return MultimodalToolOutput(
                task_kind=VisualTaskKind.PDF_PAGE_ANALYSIS.value,
                allowed=False,
                status="denied",
                answer=str(exc),
            )
        except MultimodalProviderError as exc:
            return MultimodalToolOutput(
                task_kind=VisualTaskKind.PDF_PAGE_ANALYSIS.value,
                allowed=True,
                status="provider_unavailable",
                answer=str(exc),
            )


class MultimodalVoiceImageWorkflowTool(_MultimodalToolBase):
    def __init__(
        self,
        engine: MultimodalEngine,
        approved_directories: Sequence[Path],
    ) -> None:
        super().__init__(
            engine,
            approved_directories,
            ToolMetadata(
                name="multimodal_voice_image_workflow",
                description="Run a voice-plus-image workflow with privacy and scope controls.",
                category=ToolCategory.PRODUCTIVITY,
                risk_level=ToolRiskLevel.READ_ONLY,
                side_effects=False,
                idempotent=True,
                retryable=False,
            ),
            VoiceImageWorkflowInput,
        )

    async def execute(self, params: VoiceImageWorkflowInput) -> MultimodalToolOutput:
        try:
            source_kind = (
                ImageSourceKind.SCREENSHOT if params.is_screenshot else ImageSourceKind.LOCAL_FILE
            )
            authorized = is_current_execution_approved() if params.is_screenshot else True
            if (
                params.is_screenshot
                and self._engine.config.require_screenshot_authorization
                and not authorized
            ):
                raise MultimodalPrivacyError(
                    "Screenshot/window capture requires explicit user authorization."
                )
            _, raw_bytes = load_approved_image_file(
                params.file_path,
                approved_directories=self._approved_directories,
                config=self._engine.config,
                source_kind=source_kind,
            )
            res = await self._engine.run_voice_image_workflow(
                voice_transcript=params.voice_transcript,
                image_bytes=raw_bytes,
                source_kind=source_kind,
                authorized=authorized,
                window_title=params.window_title,
                prefer_local=params.prefer_local,
            )
            return _result_to_output(res)
        except (PathSecurityError, MultimodalPrivacyError, MultimodalInputError) as exc:
            return MultimodalToolOutput(
                task_kind=VisualTaskKind.VOICE_IMAGE_WORKFLOW.value,
                allowed=False,
                status="denied",
                answer=str(exc),
            )
        except MultimodalProviderError as exc:
            return MultimodalToolOutput(
                task_kind=VisualTaskKind.VOICE_IMAGE_WORKFLOW.value,
                allowed=True,
                status="provider_unavailable",
                answer=str(exc),
            )


class MultimodalApproveFixTool(_MultimodalToolBase):
    def __init__(
        self,
        engine: MultimodalEngine,
        approved_directories: Sequence[Path],
    ) -> None:
        super().__init__(
            engine,
            approved_directories,
            ToolMetadata(
                name="multimodal_approve_fix_action",
                description="Approve a pending remediation proposed after visual diagnosis.",
                category=ToolCategory.SYSTEM,
                risk_level=ToolRiskLevel.SYSTEM_ACTION,
                side_effects=True,
                idempotent=False,
                retryable=False,
            ),
            ApproveMultimodalFixInput,
        )

    async def execute(self, params: ApproveMultimodalFixInput) -> MultimodalToolOutput:
        async def _confirm(fix: ProposedFixAction) -> dict[str, Any]:
            return {
                "action_id": fix.action_id,
                "title": fix.title,
                "approved": True,
                "executed": False,
                "tool_name": fix.tool_name,
            }

        try:
            done_fix, outcome = await self._engine.execute_proposed_fix(
                params.action_id,
                approved=is_current_execution_approved(),
                executor=_confirm,
            )
            return MultimodalToolOutput(
                task_kind=VisualTaskKind.UI_UNDERSTANDING.value,
                allowed=True,
                status="approved_recorded",
                answer=(
                    f"Recorded approval for fix '{done_fix.action_id}': {done_fix.title} "
                    "(remediation not executed automatically)."
                ),
                data=outcome,
            )
        except (KeyError, MultimodalPrivacyError) as exc:
            return MultimodalToolOutput(
                task_kind=VisualTaskKind.UI_UNDERSTANDING.value,
                allowed=False,
                status="approval_required" if isinstance(exc, MultimodalPrivacyError) else "denied",
                answer=str(exc),
            )


def create_multimodal_tools(
    engine: MultimodalEngine,
    *,
    approved_directories: Sequence[Path] = (),
) -> tuple[_MultimodalToolBase, ...]:
    """Build all 5 Phase 14 multimodal intelligence tools."""
    return (
        MultimodalAnalyzeImageTool(engine, approved_directories),
        MultimodalAnalyzeScreenshotTool(engine, approved_directories),
        MultimodalAnalyzePdfPageTool(engine, approved_directories),
        MultimodalVoiceImageWorkflowTool(engine, approved_directories),
        MultimodalApproveFixTool(engine, approved_directories),
    )
