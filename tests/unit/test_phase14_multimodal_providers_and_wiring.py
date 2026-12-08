"""Tests for Phase 14B vision adapters, PDF page extraction, and Application wiring."""

from __future__ import annotations

import json
import logging
import struct
from pathlib import Path

import httpx
import pytest

from aura.core.application import Application
from aura.core.config import Settings
from aura.multimodal import (
    ImagePrivacyLevel,
    MultimodalConfig,
    MultimodalEngine,
    OllamaVisionProvider,
    OpenAICompatibleVisionProvider,
    ProviderLocality,
    VisualTaskKind,
    analyze_pdf_page_file,
    extract_pdf_page_images,
    validate_cloud_vision_url,
    validate_local_ollama_url,
)
from aura.tools.path_security import PathSecurityError


def _sample_png(width: int = 400, height: int = 240) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    iend = struct.pack(">I", 0) + b"IEND" + b"\xaeB`\x82"
    return sig + ihdr + iend


@pytest.mark.asyncio
async def test_phase14b_ollama_and_cloud_vision_adapters_with_mock_transport() -> None:
    png = _sample_png(1024, 600)

    def _ollama_handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        body = json.loads(request.content.decode("utf-8"))
        assert body["model"] == "qwen2.5vl:7b"
        assert len(body["messages"][1]["images"]) == 1
        structured = {
            "answer": "Detected ConnectionRefusedError on port 11434.",
            "spoken_summary": "Ollama is not running on port 11434.",
            "ui_elements": [{"role": "dialog", "label": "Connection Error"}],
            "error_findings": [
                {
                    "error_type": "ConnectionRefusedError",
                    "message": "Cannot reach 127.0.0.1:11434",
                    "explanation": "Start the local Ollama service before retrying.",
                }
            ],
            "proposed_fixes": [
                {
                    "action_id": "fix-start-ollama",
                    "title": "Start Ollama service",
                    "description": "Launch local Ollama daemon after explicit user approval.",
                }
            ],
        }
        return httpx.Response(200, json={"message": {"content": json.dumps(structured)}})

    ollama_provider = OllamaVisionProvider(
        base_url="http://127.0.0.1:11434",
        model_name="qwen2.5vl:7b",
        transport=httpx.MockTransport(_ollama_handler),
    )
    engine = MultimodalEngine(config=MultimodalConfig())
    engine.register_provider(ollama_provider)

    res = await engine.analyze_screenshot(
        prompt="Explain the error shown on my screen.",
        authorized=True,
        screenshot_bytes=png,
        window_title="AURA Desktop",
    )
    assert res.provider_id == "ollama_local_vision"
    assert res.provider_locality is ProviderLocality.LOCAL
    assert len(res.error_findings) == 1
    assert res.error_findings[0].error_type == "ConnectionRefusedError"
    assert len(res.proposed_fixes) == 1
    assert res.proposed_fixes[0].requires_approval is True
    assert res.proposed_fixes[0].executed is False

    with pytest.raises(ValueError):
        validate_local_ollama_url("http://192.168.1.50:11434")
    with pytest.raises(ValueError):
        validate_cloud_vision_url("http://api.openai.com/v1")

    def _cloud_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer sk-test-vision-key"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "Diagram shows three microservices."}}]},
        )

    cloud_provider = OpenAICompatibleVisionProvider(
        base_url="https://api.openai.com/v1",
        api_key="sk-test-vision-key",
        model_name="gpt-4o-mini",
        transport=httpx.MockTransport(_cloud_handler),
    )
    cloud_engine = MultimodalEngine(
        config=MultimodalConfig(allow_cloud_vision=True),
        register_default_local_provider=False,
    )
    cloud_engine.register_provider(cloud_provider)
    cloud_res = await cloud_engine.analyze_image_bytes(
        png,
        prompt="Summarize this public architecture diagram.",
        privacy_level=ImagePrivacyLevel.PUBLIC,
        prefer_local=False,
    )
    assert cloud_res.provider_id == "cloud_openai_vision"
    assert cloud_res.provider_locality is ProviderLocality.CLOUD
    assert "microservices" in cloud_res.answer


@pytest.mark.asyncio
async def test_phase14b_pdf_page_extraction_respects_approved_directories(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()

    png = _sample_png(640, 360)
    synthetic_pdf = b"%PDF-1.4\n%embedded-image\n" + png + b"\n%%EOF\n"
    pdf_inside = approved / "report.pdf"
    pdf_outside = outside / "private.pdf"
    pdf_inside.write_bytes(synthetic_pdf)
    pdf_outside.write_bytes(synthetic_pdf)

    engine = MultimodalEngine(approved_directories=(approved,))
    resolved, imgs = extract_pdf_page_images(
        pdf_inside,
        1,
        approved_directories=(approved,),
        config=engine.config,
    )
    assert resolved == pdf_inside.resolve()
    assert len(imgs) == 1

    res = await analyze_pdf_page_file(
        engine,
        pdf_inside,
        1,
        prompt="Describe the figure on page 1.",
        approved_directories=(approved,),
    )
    assert res.task_kind is VisualTaskKind.PDF_PAGE_ANALYSIS
    assert "page=1" in res.input_scope

    with pytest.raises(PathSecurityError):
        extract_pdf_page_images(
            pdf_outside,
            1,
            approved_directories=(approved,),
            config=engine.config,
        )


@pytest.mark.asyncio
async def test_phase14b_settings_and_application_wires_multimodal_engine(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        multimodal_allow_cloud_vision=False,
        multimodal_max_audit_entries=250,
    )
    cfg = settings.to_multimodal_config()
    assert isinstance(cfg, MultimodalConfig)
    assert cfg.allow_cloud_vision is False
    assert cfg.max_audit_entries == 250

    app = Application(settings, logging.getLogger("test.aura.phase14b"))
    assert isinstance(app.multimodal_engine, MultimodalEngine)
    assert app.multimodal_engine.is_started is False

    await app.start()
    try:
        assert app.multimodal_engine.is_started is True
        assert len(app.multimodal_engine.router.list_specs()) >= 1
    finally:
        await app.shutdown()
        assert app.multimodal_engine.is_started is False
