"""Core Phase 14 MultimodalEngine orchestrating visual tasks, privacy, and approvals."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from aura.multimodal.contracts import (
    ImageInputRecord,
    ImagePrivacyLevel,
    ImageSourceKind,
    MultimodalAuditEntry,
    MultimodalConfig,
    ProposedFixAction,
    ProviderLocality,
    VisionAnalysisRequest,
    VisionAnalysisResult,
    VisualTaskKind,
)
from aura.multimodal.privacy import (
    MultimodalInputError,
    MultimodalPrivacyError,
    load_approved_image_file,
    validate_image_bytes,
)
from aura.multimodal.providers import MultimodalProviderError
from aura.multimodal.router import (
    LocalHeuristicVisionProvider,
    MultimodalProviderRouter,
    VisionProvider,
)

ScreenshotCaptureFn = Callable[[], Awaitable[tuple[bytes, str | None]]]
FixExecutorFn = Callable[[ProposedFixAction], Awaitable[dict[str, Any]]]


class MultimodalEngine:
    """Privacy-aware multimodal reasoning service with provider routing and audit trail."""

    def __init__(
        self,
        *,
        config: MultimodalConfig | None = None,
        approved_directories: Sequence[Path] = (),
        register_default_local_provider: bool = True,
        screenshot_capturer: ScreenshotCaptureFn | None = None,
    ) -> None:
        self._config = config if config is not None else MultimodalConfig()
        self._approved_directories = tuple(approved_directories)
        self._router = MultimodalProviderRouter(self._config)
        self._screenshot_capturer = screenshot_capturer
        self._audit_log: list[MultimodalAuditEntry] = []
        self._pending_fixes: dict[str, ProposedFixAction] = {}
        self._started = False

        if register_default_local_provider:
            self._router.register(LocalHeuristicVisionProvider())

    @property
    def name(self) -> str:
        """Lifecycle component identifier."""
        return "multimodal_intelligence"

    @property
    def is_started(self) -> bool:
        """Return whether the multimodal engine has started."""
        return self._started

    @property
    def config(self) -> MultimodalConfig:
        """Return active multimodal configuration."""
        return self._config

    @property
    def router(self) -> MultimodalProviderRouter:
        """Return the multimodal provider router."""
        return self._router

    async def start(self) -> None:
        """Start the multimodal service without initiating network or camera/screen capture."""
        self._started = True

    async def stop(self) -> None:
        from aura.multimodal.providers import close_multimodal_providers

        await close_multimodal_providers(getattr(self, "_router", None))
        """Stop the multimodal service cleanly."""
        self._started = False

    def register_provider(self, provider: VisionProvider) -> None:
        """Register an additional local or cloud vision provider."""
        self._router.register(provider)

    def audit_entries(self) -> tuple[MultimodalAuditEntry, ...]:
        """Return redacted multimodal audit entries (no raw image bytes)."""
        return tuple(self._audit_log)

    def pending_fixes(self) -> tuple[ProposedFixAction, ...]:
        """Return proposed fixes awaiting explicit user approval."""
        return tuple(self._pending_fixes.values())

    def _record_audit(
        self,
        *,
        task_kind: VisualTaskKind,
        source_kind: ImageSourceKind,
        outcome: str,
        detail: str,
        image_digest: str = "",
        provider_id: str = "none",
    ) -> None:
        entry = MultimodalAuditEntry(
            audit_id=f"mm-aud-{uuid.uuid4().hex[:12]}",
            task_kind=task_kind,
            source_kind=source_kind,
            image_digest=image_digest[:64],
            provider_id=provider_id[:64],
            outcome=outcome[:64],
            detail=detail[:512],
        )
        self._audit_log.append(entry)
        if len(self._audit_log) > self._config.max_audit_entries:
            self._audit_log = self._audit_log[-self._config.max_audit_entries :]

    async def analyze_image_bytes(
        self,
        image_bytes: bytes,
        *,
        prompt: str,
        task_kind: VisualTaskKind = VisualTaskKind.IMAGE_ANALYSIS,
        source_kind: ImageSourceKind = ImageSourceKind.IN_MEMORY_BYTES,
        source_label: str = "uploaded_image",
        page_number: int | None = None,
        window_title: str | None = None,
        authorized: bool = True,
        privacy_level: ImagePrivacyLevel | None = None,
        voice_transcript: str | None = None,
        prefer_local: bool = True,
        allow_cloud_override: bool = False,
    ) -> VisionAnalysisResult:
        """Validate visual bytes, route to an allowed provider, and record redacted audit."""
        try:
            record = validate_image_bytes(
                image_bytes,
                source_kind=source_kind,
                config=self._config,
                source_label=source_label,
                page_number=page_number,
                window_title=window_title,
                authorized=authorized,
                privacy_level=privacy_level,
            )
        except (MultimodalInputError, MultimodalPrivacyError) as exc:
            self._record_audit(
                task_kind=task_kind,
                source_kind=source_kind,
                outcome="rejected_input",
                detail=str(exc),
            )
            raise

        return await self._execute_analysis(
            record=record,
            image_bytes=image_bytes,
            prompt=prompt,
            task_kind=task_kind,
            voice_transcript=voice_transcript,
            prefer_local=prefer_local,
            allow_cloud_override=allow_cloud_override,
        )

    async def analyze_image_file(
        self,
        file_path: str | Path,
        *,
        prompt: str,
        task_kind: VisualTaskKind = VisualTaskKind.VISUAL_QA,
        privacy_level: ImagePrivacyLevel | None = None,
        prefer_local: bool = True,
        allow_cloud_override: bool = False,
    ) -> VisionAnalysisResult:
        """Analyze an image file confined strictly to approved directories."""
        try:
            record, raw = load_approved_image_file(
                file_path,
                approved_directories=self._approved_directories,
                config=self._config,
                source_kind=ImageSourceKind.LOCAL_FILE,
                privacy_level=privacy_level,
            )
        except Exception as exc:
            self._record_audit(
                task_kind=task_kind,
                source_kind=ImageSourceKind.LOCAL_FILE,
                outcome="denied_file_scope",
                detail=str(exc),
            )
            raise

        return await self._execute_analysis(
            record=record,
            image_bytes=raw,
            prompt=prompt,
            task_kind=task_kind,
            prefer_local=prefer_local,
            allow_cloud_override=allow_cloud_override,
        )

    async def analyze_screenshot(
        self,
        *,
        prompt: str,
        authorized: bool,
        screenshot_bytes: bytes | None = None,
        window_title: str | None = None,
        task_kind: VisualTaskKind = VisualTaskKind.SCREENSHOT_UNDERSTANDING,
        voice_transcript: str | None = None,
        prefer_local: bool = True,
        allow_cloud_override: bool = False,
    ) -> VisionAnalysisResult:
        """Obtain or accept an authorized screenshot, analyze it, and gate any fix actions."""
        if self._config.require_screenshot_authorization and not authorized:
            msg = "Screenshot analysis denied: explicit user authorization is required."
            self._record_audit(
                task_kind=task_kind,
                source_kind=ImageSourceKind.SCREENSHOT,
                outcome="denied_unauthorized_screenshot",
                detail=msg,
            )
            raise MultimodalPrivacyError(msg)

        raw = screenshot_bytes
        detected_title = window_title
        if raw is None:
            if self._screenshot_capturer is None:
                raise MultimodalInputError(
                    "No screenshot bytes provided and no screenshot capturer is attached."
                )
            raw, captured_title = await self._screenshot_capturer()
            if detected_title is None:
                detected_title = captured_title

        return await self.analyze_image_bytes(
            raw,
            prompt=prompt,
            task_kind=task_kind,
            source_kind=ImageSourceKind.SCREENSHOT,
            source_label=detected_title or "authorized_screenshot",
            window_title=detected_title,
            authorized=authorized,
            voice_transcript=voice_transcript,
            prefer_local=prefer_local,
            allow_cloud_override=allow_cloud_override,
        )

    async def analyze_pdf_page_image(
        self,
        page_image_bytes: bytes,
        *,
        pdf_name: str,
        page_number: int,
        prompt: str,
        prefer_local: bool = True,
        allow_cloud_override: bool = False,
    ) -> VisionAnalysisResult:
        """Analyze a rendered or extracted PDF page image with page locator provenance."""
        if page_number < 1:
            raise MultimodalInputError("PDF page_number must be >= 1.")
        return await self.analyze_image_bytes(
            page_image_bytes,
            prompt=prompt,
            task_kind=VisualTaskKind.PDF_PAGE_ANALYSIS,
            source_kind=ImageSourceKind.PDF_PAGE,
            source_label=f"{pdf_name}#page={page_number}",
            page_number=page_number,
            authorized=True,
            privacy_level=ImagePrivacyLevel.PERSONAL,
            prefer_local=prefer_local,
            allow_cloud_override=allow_cloud_override,
        )

    async def run_voice_image_workflow(
        self,
        *,
        voice_transcript: str,
        image_bytes: bytes,
        source_kind: ImageSourceKind = ImageSourceKind.SCREENSHOT,
        authorized: bool = True,
        window_title: str | None = None,
        prefer_local: bool = True,
    ) -> VisionAnalysisResult:
        """Combine a spoken transcript with an authorized visual input into one response."""
        clean_transcript = voice_transcript.strip()
        if not clean_transcript:
            raise MultimodalInputError("Voice transcript must not be empty.")
        return await self.analyze_image_bytes(
            image_bytes,
            prompt=clean_transcript,
            task_kind=VisualTaskKind.VOICE_IMAGE_WORKFLOW,
            source_kind=source_kind,
            source_label=window_title or "voice_image_input",
            window_title=window_title,
            authorized=authorized,
            voice_transcript=clean_transcript,
            prefer_local=prefer_local,
        )

    async def execute_proposed_fix(
        self,
        action_id: str,
        *,
        approved: bool,
        executor: FixExecutorFn,
    ) -> tuple[ProposedFixAction, dict[str, Any]]:
        """Execute a proposed fix ONLY after explicit user approval."""
        fix = self._pending_fixes.get(action_id)
        if fix is None:
            raise KeyError(f"Unknown proposed fix action_id: {action_id}")

        needs_approval = fix.requires_approval or self._config.require_approval_for_fix_actions
        if needs_approval and not approved:
            self._record_audit(
                task_kind=VisualTaskKind.UI_UNDERSTANDING,
                source_kind=ImageSourceKind.SCREENSHOT,
                outcome="denied_fix_unapproved",
                detail=f"Proposed fix '{action_id}' blocked pending explicit user approval.",
            )
            raise MultimodalPrivacyError(
                f"Fix action '{action_id}' requires explicit user approval before execution."
            )

        approved_fix = fix.model_copy(update={"approved": True})
        outcome_data = await executor(approved_fix)
        executed_fix = approved_fix.model_copy(update={"executed": True})
        self._pending_fixes.pop(action_id, None)
        self._record_audit(
            task_kind=VisualTaskKind.UI_UNDERSTANDING,
            source_kind=ImageSourceKind.SCREENSHOT,
            outcome="executed_approved_fix",
            detail=f"Executed approved fix '{action_id}': {executed_fix.title}",
        )
        return executed_fix, outcome_data

    async def _execute_analysis(
        self,
        *,
        record: ImageInputRecord,
        image_bytes: bytes,
        prompt: str,
        task_kind: VisualTaskKind,
        voice_transcript: str | None = None,
        prefer_local: bool = True,
        allow_cloud_override: bool = False,
    ) -> VisionAnalysisResult:
        req = VisionAnalysisRequest(
            request_id=f"vis-{uuid.uuid4().hex[:12]}",
            task_kind=task_kind,
            prompt=prompt,
            image=record,
            voice_transcript=voice_transcript,
            prefer_local=prefer_local,
            allow_cloud_override=allow_cloud_override,
        )
        try:
            provider, privacy_notes = self._router.select_provider(req)
        except MultimodalPrivacyError as exc:
            self._record_audit(
                task_kind=task_kind,
                source_kind=record.source_kind,
                image_digest=record.sha256_digest,
                outcome="blocked_by_privacy_router",
                detail=str(exc),
            )
            raise

        try:
            raw_resp = await provider.analyze(req, image_bytes)
        except MultimodalProviderError as exc:
            fallback_provider: VisionProvider | None = None
            fallback_notes: tuple[str, ...] = ()
            if provider.spec.locality is ProviderLocality.LOCAL:
                try:
                    cand, fb_notes = self._router.select_provider(
                        req,
                        exclude_provider_ids=frozenset({provider.spec.provider_id}),
                    )
                    if cand.spec.locality is ProviderLocality.LOCAL:
                        fallback_provider = cand
                        fallback_notes = fb_notes
                except MultimodalPrivacyError, RuntimeError:
                    fallback_provider = None

            if fallback_provider is None:
                self._record_audit(
                    task_kind=task_kind,
                    source_kind=record.source_kind,
                    image_digest=record.sha256_digest,
                    provider_id=provider.spec.provider_id,
                    outcome="provider_error",
                    detail=str(exc),
                )
                raise

            primary_id = provider.spec.provider_id
            provider = fallback_provider
            privacy_notes = (
                *privacy_notes,
                f"Fallback from {primary_id}: {exc}",
                *fallback_notes,
            )
            raw_resp = await provider.analyze(req, image_bytes)
            raw_resp.metadata["primary_provider_error"] = str(exc)
            raw_resp.metadata["fallback_from_provider"] = primary_id
        normalized_fixes = tuple(
            fix.model_copy(update={"requires_approval": True, "executed": False})
            for fix in raw_resp.proposed_fixes
        )
        for fix in normalized_fixes:
            self._pending_fixes[fix.action_id] = fix

        scope_parts = [
            f"source={record.source_kind.value}",
            f"label={record.source_label or 'unnamed'}",
            f"privacy={record.privacy_level.value}",
            f"mime={record.mime_type}",
            f"bytes={record.size_bytes}",
        ]
        if record.page_number is not None:
            scope_parts.append(f"page={record.page_number}")

        result = VisionAnalysisResult(
            request_id=req.request_id,
            task_kind=task_kind,
            provider_id=provider.spec.provider_id,
            model_name=provider.spec.model_name,
            provider_locality=provider.spec.locality,
            image_digest=record.sha256_digest,
            input_scope="; ".join(scope_parts),
            answer=raw_resp.answer,
            spoken_summary=raw_resp.spoken_summary or raw_resp.answer[:240],
            ui_elements=raw_resp.ui_elements,
            error_findings=raw_resp.error_findings,
            proposed_fixes=normalized_fixes,
            privacy_notes=privacy_notes,
            metadata=raw_resp.metadata,
        )
        self._record_audit(
            task_kind=task_kind,
            source_kind=record.source_kind,
            image_digest=record.sha256_digest,
            provider_id=provider.spec.provider_id,
            outcome="analyzed",
            detail=(
                f"Analyzed via {provider.spec.provider_id} ({provider.spec.locality.value}); "
                f"findings={len(result.error_findings)}, fixes={len(result.proposed_fixes)}."
            ),
        )
        return result
