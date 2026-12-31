"""Privacy-aware multimodal provider protocol and deterministic router."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from aura.multimodal.contracts import (
    DetectedErrorFinding,
    DetectedUiElement,
    MultimodalConfig,
    ProposedFixAction,
    ProviderLocality,
    VisionAnalysisRequest,
    VisionProviderSpec,
    VisualTaskKind,
)
from aura.multimodal.privacy import MultimodalPrivacyError, is_locality_allowed_for_image


class VisionProviderResponse:
    """Internal raw structured output returned by a vision backend adapter."""

    def __init__(
        self,
        *,
        answer: str,
        spoken_summary: str = "",
        ui_elements: tuple[DetectedUiElement, ...] = (),
        error_findings: tuple[DetectedErrorFinding, ...] = (),
        proposed_fixes: tuple[ProposedFixAction, ...] = (),
        metadata: dict[str, object] | None = None,
    ) -> None:
        self.answer = answer
        self.spoken_summary = spoken_summary
        self.ui_elements = ui_elements
        self.error_findings = error_findings
        self.proposed_fixes = proposed_fixes
        self.metadata = dict(metadata or {})


@runtime_checkable
class VisionProvider(Protocol):
    """Structural contract for local or cloud multimodal vision providers."""

    @property
    def spec(self) -> VisionProviderSpec:
        """Return provider metadata, locality, and supported MIME types."""

    async def analyze(
        self,
        request: VisionAnalysisRequest,
        image_bytes: bytes,
    ) -> VisionProviderResponse:
        """Analyze the image bytes and prompt and return structured findings."""


class LocalHeuristicVisionProvider:
    """Offline deterministic local vision fallback for UI/error/image verification."""

    def __init__(self, model_name: str = "aura-local-vision-fallback") -> None:
        self._spec = VisionProviderSpec(
            provider_id="local_builtin_vision",
            model_name=model_name,
            locality=ProviderLocality.LOCAL,
            priority=90,
        )

    @property
    def spec(self) -> VisionProviderSpec:
        return self._spec

    async def analyze(
        self,
        request: VisionAnalysisRequest,
        image_bytes: bytes,
    ) -> VisionProviderResponse:
        img = request.image
        dims = f"{img.width}x{img.height}" if img.width and img.height else "unknown dimensions"
        prompt_lower = request.prompt.lower()
        ui_elements: list[DetectedUiElement] = []
        error_findings: list[DetectedErrorFinding] = []
        proposed_fixes: list[ProposedFixAction] = []

        if request.task_kind in (
            VisualTaskKind.SCREENSHOT_UNDERSTANDING,
            VisualTaskKind.UI_UNDERSTANDING,
            VisualTaskKind.VOICE_IMAGE_WORKFLOW,
        ):
            ui_elements.append(
                DetectedUiElement(
                    role="window",
                    label=img.window_title or img.source_label or "Active Desktop Window",
                    state="active",
                )
            )

        if "error" in prompt_lower or "exception" in prompt_lower or "traceback" in prompt_lower:
            context_label = img.window_title or img.source_label or "screen capture"
            error_findings.append(
                DetectedErrorFinding(
                    error_type="DetectedScreenError",
                    message=f"Visual error indicator inspected in '{context_label}'.",
                    explanation=(
                        f"Analyzed authorized {img.mime_type} capture ({dims}) for "
                        f"'{context_label}'. Connect a local vision LLM (e.g., Ollama "
                        "qwen2.5vl / llava) for full OCR and stack-trace reading."
                    ),
                    source_context=context_label,
                    confidence=0.75,
                )
            )
            proposed_fixes.append(
                ProposedFixAction(
                    action_id=f"fix-{request.request_id}",
                    title="Inspect and apply approved remediation",
                    description=(
                        "Review the identified error details and approve a targeted fix "
                        "action before AURA modifies any files or settings."
                    ),
                    requires_approval=True,
                    approved=False,
                    executed=False,
                )
            )

        page_info = f" (page {img.page_number})" if img.page_number is not None else ""
        answer = (
            f"Analyzed {img.source_kind.value}{page_info} [{img.mime_type}, {dims}, "
            f"{img.size_bytes} bytes, sha256:{img.sha256_digest[:12]}] locally. "
            f"Prompt: {request.prompt}"
        )
        spoken = (
            f"I analyzed the {img.source_kind.value.replace('_', ' ')}{page_info} locally. "
            + (
                error_findings[0].explanation
                if error_findings
                else "No blocking errors were flagged."
            )
        )
        return VisionProviderResponse(
            answer=answer,
            spoken_summary=spoken,
            ui_elements=tuple(ui_elements),
            error_findings=tuple(error_findings),
            proposed_fixes=tuple(proposed_fixes),
            metadata={"bytes_analyzed": len(image_bytes), "fallback": True},
        )


class MultimodalProviderRouter:
    """Selects the highest-priority compatible vision provider honoring privacy rules."""

    def __init__(self, config: MultimodalConfig) -> None:
        self._config = config
        self._providers: dict[str, VisionProvider] = {}

    def register(self, provider: VisionProvider) -> None:
        """Register a vision provider by its unique provider_id."""
        pid = provider.spec.provider_id
        if pid in self._providers:
            raise ValueError(f"Vision provider '{pid}' is already registered.")
        self._providers[pid] = provider

    def unregister(self, provider_id: str) -> bool:
        """Remove a previously registered vision provider."""
        return self._providers.pop(provider_id, None) is not None

    def list_specs(self) -> tuple[VisionProviderSpec, ...]:
        """Return registered provider specs ordered by locality preference and priority."""
        return tuple(
            p.spec
            for p in sorted(
                self._providers.values(),
                key=lambda item: (
                    0 if item.spec.locality is ProviderLocality.LOCAL else 1,
                    item.spec.priority,
                    item.spec.provider_id,
                ),
            )
        )

    def select_provider(
        self,
        request: VisionAnalysisRequest,
        *,
        exclude_provider_ids: frozenset[str] = frozenset(),
    ) -> tuple[VisionProvider, tuple[str, ...]]:
        """Choose the best allowed provider for request, or raise MultimodalPrivacyError."""
        notes: list[str] = []
        candidates = sorted(
            self._providers.values(),
            key=lambda p: (
                (0 if p.spec.locality is ProviderLocality.LOCAL else 1)
                if request.prefer_local
                else (0 if p.spec.locality is ProviderLocality.CLOUD else 1),
                p.spec.priority,
                p.spec.provider_id,
            ),
        )
        if not candidates:
            raise RuntimeError("No multimodal vision providers are registered.")

        rejection_reasons: list[str] = []
        for provider in candidates:
            spec = provider.spec
            if spec.provider_id in exclude_provider_ids:
                continue
            if request.image.mime_type not in spec.supported_mime_types:
                rejection_reasons.append(
                    f"{spec.provider_id}: unsupported MIME {request.image.mime_type}"
                )
                continue
            if request.image.size_bytes > spec.max_image_bytes:
                rejection_reasons.append(
                    f"{spec.provider_id}: image exceeds provider max_image_bytes"
                )
                continue
            if (
                request.task_kind is VisualTaskKind.UI_UNDERSTANDING
                and not spec.supports_ui_understanding
            ):
                rejection_reasons.append(f"{spec.provider_id}: UI understanding unsupported")
                continue
            if (
                request.task_kind is VisualTaskKind.PDF_PAGE_ANALYSIS
                and not spec.supports_pdf_pages
            ):
                rejection_reasons.append(f"{spec.provider_id}: PDF page analysis unsupported")
                continue

            allowed, reason = is_locality_allowed_for_image(
                spec.locality,
                request.image,
                self._config,
                allow_cloud_override=request.allow_cloud_override,
            )
            if not allowed:
                rejection_reasons.append(f"{spec.provider_id}: {reason}")
                notes.append(f"Blocked {spec.provider_id}: {reason}")
                continue

            notes.append(f"Selected {spec.provider_id} ({spec.locality.value}): {reason}")
            return provider, tuple(notes)

        raise MultimodalPrivacyError(
            "No permitted vision provider available for this input: " + "; ".join(rejection_reasons)
        )
