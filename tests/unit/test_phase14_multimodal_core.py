"""Unit tests for Phase 14A multimodal core, privacy controls, routing & approvals."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from aura.multimodal import (
    DetectedErrorFinding,
    DetectedUiElement,
    ImagePrivacyLevel,
    ImageSourceKind,
    MultimodalConfig,
    MultimodalEngine,
    MultimodalInputError,
    MultimodalPrivacyError,
    ProposedFixAction,
    ProviderLocality,
    VisionAnalysisRequest,
    VisionProviderResponse,
    VisionProviderSpec,
    VisualTaskKind,
)
from aura.tools.path_security import PathSecurityError


def _sample_png(width: int = 320, height: int = 200) -> bytes:
    """Create a minimal valid PNG header + IHDR + IEND for deterministic offline tests."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    iend = struct.pack(">I", 0) + b"IEND" + b"\xaeB`\x82"
    return sig + ihdr + iend


class _StubVisionProvider:
    def __init__(self, spec: VisionProviderSpec) -> None:
        self._spec = spec
        self.calls: list[str] = []

    @property
    def spec(self) -> VisionProviderSpec:
        return self._spec

    async def analyze(
        self,
        request: VisionAnalysisRequest,
        image_bytes: bytes,
    ) -> VisionProviderResponse:
        self.calls.append(request.request_id)
        return VisionProviderResponse(
            answer=f"[{self._spec.provider_id}] ModuleNotFoundError: No module named 'httpx'",
            spoken_summary="Python cannot find the httpx package in this virtual environment.",
            ui_elements=(
                DetectedUiElement(role="terminal", label="PowerShell Error Output"),
                DetectedUiElement(role="button", label="Run Terminal Fix"),
            ),
            error_findings=(
                DetectedErrorFinding(
                    error_type="ModuleNotFoundError",
                    message="No module named 'httpx'",
                    explanation="Install httpx into the project's active virtual environment.",
                    source_context=request.image.window_title or "VS Code",
                    confidence=0.96,
                ),
            ),
            proposed_fixes=(
                ProposedFixAction(
                    action_id="fix-install-httpx",
                    title="Sync dependencies with uv",
                    description="Run uv sync inside the workspace after explicit approval.",
                    tool_name="run_terminal_command",
                    tool_arguments={"command": "uv sync"},
                    requires_approval=True,
                ),
            ),
            metadata={"bytes": len(image_bytes)},
        )


@pytest.mark.asyncio
async def test_phase14a_screen_error_explanation_requires_auth_and_fix_approval() -> None:
    png = _sample_png(1280, 720)
    engine = MultimodalEngine(
        config=MultimodalConfig(),
        screenshot_capturer=_make_capturer(png, "VS Code - aura"),
    )
    local_vlm = _StubVisionProvider(
        VisionProviderSpec(
            provider_id="ollama_qwen25vl",
            model_name="qwen2.5vl:7b",
            locality=ProviderLocality.LOCAL,
            priority=5,
        )
    )
    engine.register_provider(local_vlm)

    with pytest.raises(MultimodalPrivacyError):
        await engine.analyze_screenshot(
            prompt="Explain the error shown on my screen.",
            authorized=False,
        )

    res = await engine.analyze_screenshot(
        prompt="Explain the error shown on my screen.",
        authorized=True,
        task_kind=VisualTaskKind.UI_UNDERSTANDING,
    )
    assert res.provider_id == "ollama_qwen25vl"
    assert res.provider_locality is ProviderLocality.LOCAL
    assert "source=screenshot" in res.input_scope
    assert len(res.error_findings) == 1
    assert res.error_findings[0].error_type == "ModuleNotFoundError"
    assert len(res.ui_elements) == 2
    assert len(res.proposed_fixes) == 1
    fix_id = res.proposed_fixes[0].action_id

    executed_calls: list[str] = []

    async def _exec(fix: ProposedFixAction) -> dict[str, str]:
        executed_calls.append(fix.action_id)
        return {"status": "synced"}

    with pytest.raises(MultimodalPrivacyError):
        await engine.execute_proposed_fix(fix_id, approved=False, executor=_exec)
    assert executed_calls == []

    done_fix, out = await engine.execute_proposed_fix(fix_id, approved=True, executor=_exec)
    assert done_fix.approved is True
    assert done_fix.executed is True
    assert out["status"] == "synced"
    assert executed_calls == [fix_id]


@pytest.mark.asyncio
async def test_phase14a_privacy_blocks_cloud_vision_for_sensitive_and_default_inputs() -> None:
    png = _sample_png(640, 480)
    cloud_only_engine = MultimodalEngine(
        config=MultimodalConfig(allow_cloud_vision=False),
        register_default_local_provider=False,
    )
    cloud_provider = _StubVisionProvider(
        VisionProviderSpec(
            provider_id="cloud_vision_api",
            model_name="gpt-4o-vision",
            locality=ProviderLocality.CLOUD,
            priority=1,
        )
    )
    cloud_only_engine.register_provider(cloud_provider)

    with pytest.raises(MultimodalPrivacyError):
        await cloud_only_engine.analyze_image_bytes(
            png,
            prompt="Describe this image.",
            source_kind=ImageSourceKind.IN_MEMORY_BYTES,
        )

    cloud_enabled_engine = MultimodalEngine(
        config=MultimodalConfig(
            allow_cloud_vision=True,
            allow_cloud_for_screenshots=True,
        ),
        register_default_local_provider=False,
    )
    cloud_enabled_engine.register_provider(cloud_provider)
    with pytest.raises(MultimodalPrivacyError):
        await cloud_enabled_engine.analyze_screenshot(
            prompt="What is on screen?",
            authorized=True,
            screenshot_bytes=png,
            window_title="1Password Vault - Credentials",
            allow_cloud_override=True,
        )

    ok = await cloud_enabled_engine.analyze_image_bytes(
        png,
        prompt="Identify shapes in this diagram.",
        privacy_level=ImagePrivacyLevel.PUBLIC,
        prefer_local=False,
    )
    assert ok.provider_id == "cloud_vision_api"
    assert ok.provider_locality is ProviderLocality.CLOUD


@pytest.mark.asyncio
async def test_phase14a_approved_file_boundary_pdf_page_and_voice_image_workflow(
    tmp_path: Path,
) -> None:
    approved_dir = tmp_path / "approved"
    outside_dir = tmp_path / "outside"
    approved_dir.mkdir()
    outside_dir.mkdir()

    png = _sample_png(800, 600)
    inside_img = approved_dir / "diagram.png"
    outside_img = outside_dir / "secret.png"
    inside_img.write_bytes(png)
    outside_img.write_bytes(png)

    engine = MultimodalEngine(approved_directories=(approved_dir,))

    file_res = await engine.analyze_image_file(
        inside_img,
        prompt="What does this diagram show?",
        task_kind=VisualTaskKind.VISUAL_QA,
    )
    assert file_res.provider_locality is ProviderLocality.LOCAL
    assert "label=diagram.png" in file_res.input_scope
    assert len(file_res.image_digest) == 64

    with pytest.raises((PathSecurityError, MultimodalPrivacyError)):
        await engine.analyze_image_file(outside_img, prompt="Read this file")

    pdf_res = await engine.analyze_pdf_page_image(
        png,
        pdf_name="architecture.pdf",
        page_number=4,
        prompt="Summarize the architecture block diagram on page 4.",
    )
    assert pdf_res.task_kind is VisualTaskKind.PDF_PAGE_ANALYSIS
    assert "page=4" in pdf_res.input_scope

    vi_res = await engine.run_voice_image_workflow(
        voice_transcript="Explain the error shown on my screen.",
        image_bytes=png,
        source_kind=ImageSourceKind.SCREENSHOT,
        authorized=True,
        window_title="Terminal",
    )
    assert vi_res.task_kind is VisualTaskKind.VOICE_IMAGE_WORKFLOW
    assert vi_res.spoken_summary
    assert len(vi_res.proposed_fixes) == 1

    with pytest.raises(MultimodalInputError):
        await engine.analyze_image_bytes(b"not-an-image-payload", prompt="Analyze")


def _make_capturer(data: bytes, title: str | None):
    async def _cap() -> tuple[bytes, str | None]:
        return data, title

    return _cap
