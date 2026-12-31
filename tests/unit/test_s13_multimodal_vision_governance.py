"""Section 13 governance tests: SEC-001 auth ordering, size bounds, and Ollama VLM resilience."""

from __future__ import annotations

import json
import struct
from pathlib import Path

import httpx
import pytest

from aura.multimodal.contracts import MultimodalConfig, ProviderLocality
from aura.multimodal.engine import MultimodalEngine
from aura.multimodal.privacy import MultimodalInputError, load_approved_image_file
from aura.multimodal.providers import (
    MultimodalProviderError,
    OllamaVisionProvider,
    OpenAICompatibleVisionProvider,
)
from aura.tools.multimodal import (
    AnalyzeScreenshotInput,
    MultimodalAnalyzeScreenshotTool,
    MultimodalVoiceImageWorkflowTool,
    VoiceImageWorkflowInput,
)


def _sample_png(width: int = 320, height: int = 200) -> bytes:
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    iend = struct.pack(">I", 0) + b"IEND" + b"\xaeB`\x82"
    return sig + ihdr + iend


@pytest.mark.asyncio
async def test_s13_1_unauthorized_screenshot_tools_do_not_read_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approved = tmp_path / "approved"
    approved.mkdir()
    img_path = approved / "screen.png"
    img_path.write_bytes(_sample_png())

    called = False

    def _forbidden_loader(*_args: object, **_kwargs: object) -> object:
        nonlocal called
        called = True
        raise AssertionError("File loader must not be called before authorization check.")

    monkeypatch.setattr("aura.tools.multimodal.load_approved_image_file", _forbidden_loader)

    engine = MultimodalEngine(approved_directories=(approved,))
    shot_tool = MultimodalAnalyzeScreenshotTool(engine, (approved,))
    shot_res = await shot_tool.execute(
        AnalyzeScreenshotInput(prompt="Inspect screen", screenshot_path=str(img_path))
    )
    assert shot_res.allowed is False
    assert shot_res.status == "denied"
    assert called is False

    vi_tool = MultimodalVoiceImageWorkflowTool(engine, (approved,))
    vi_res = await vi_tool.execute(
        VoiceImageWorkflowInput(
            voice_transcript="Explain error",
            file_path=str(img_path),
            is_screenshot=True,
        )
    )
    assert vi_res.allowed is False
    assert vi_res.status == "denied"
    assert called is False


def test_s13_2_large_image_file_rejected_before_reading_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approved = tmp_path / "approved"
    approved.mkdir()
    big_file = approved / "huge.png"
    big_file.write_bytes(_sample_png() + (b"\x00" * 1536))

    cfg = MultimodalConfig(max_image_bytes=1024)
    read_called = False
    orig_read_bytes = Path.read_bytes

    def _spy_read_bytes(self: Path) -> bytes:
        nonlocal read_called
        if self.name == "huge.png":
            read_called = True
        return orig_read_bytes(self)

    monkeypatch.setattr(Path, "read_bytes", _spy_read_bytes)

    with pytest.raises(MultimodalInputError, match="exceeds max_image_bytes"):
        load_approved_image_file(big_file, approved_directories=(approved,), config=cfg)

    assert read_called is False


@pytest.mark.asyncio
async def test_s13_2_ollama_missing_model_falls_back_locally_and_never_escalates_to_cloud(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approved = tmp_path / "approved"
    approved.mkdir()
    img_path = approved / "desktop.png"
    img_path.write_bytes(_sample_png(640, 360))

    def _missing_model_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            404,
            json={"error": "model 'qwen3-vl:8b-instruct' not found"},
        )

    cloud_called = False

    def _cloud_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal cloud_called
        cloud_called = True
        return httpx.Response(200, json={"choices": [{"message": {"content": "cloud"}}]})

    ollama = OllamaVisionProvider(
        model_name="qwen3-vl:8b-instruct",
        transport=httpx.MockTransport(_missing_model_handler),
    )
    cloud = OpenAICompatibleVisionProvider(
        base_url="https://api.openai.com/v1",
        api_key="sk-test-never-used",
        model_name="gpt-4o-mini",
        transport=httpx.MockTransport(_cloud_handler),
    )

    # With default local fallback enabled, missing Ollama VLM degrades to local_builtin_vision.
    engine = MultimodalEngine(
        config=MultimodalConfig(allow_cloud_vision=True, allow_cloud_for_screenshots=True),
        approved_directories=(approved,),
    )
    engine.register_provider(ollama)
    engine.register_provider(cloud)

    shot_tool = MultimodalAnalyzeScreenshotTool(engine, (approved,))
    with monkeypatch.context() as mp:
        mp.setattr("aura.tools.multimodal.is_current_execution_approved", lambda: True)
        out = await shot_tool.execute(
            AnalyzeScreenshotInput(
                prompt="Explain this error dialog",
                screenshot_path=str(img_path),
                window_title="Terminal",
            )
        )

    assert out.allowed is True
    assert out.status == "analyzed"
    assert out.provider_id == "local_builtin_vision"
    assert out.provider_locality == ProviderLocality.LOCAL.value
    assert cloud_called is False
    assert any("qwen3-vl:8b-instruct" in note for note in out.privacy_notes)

    # Without a local fallback, missing Ollama VLM never escalates to cloud and returns
    # structured provider_unavailable output cleanly.
    strict_engine = MultimodalEngine(
        config=MultimodalConfig(allow_cloud_vision=True, allow_cloud_for_screenshots=True),
        approved_directories=(approved,),
        register_default_local_provider=False,
    )
    strict_engine.register_provider(ollama)
    strict_engine.register_provider(cloud)

    strict_tool = MultimodalAnalyzeScreenshotTool(strict_engine, (approved,))
    with monkeypatch.context() as mp:
        mp.setattr("aura.tools.multimodal.is_current_execution_approved", lambda: True)
        unavail = await strict_tool.execute(
            AnalyzeScreenshotInput(
                prompt="Inspect error",
                screenshot_path=str(img_path),
            )
        )

    assert unavail.allowed is True
    assert unavail.status == "provider_unavailable"
    assert "qwen3-vl:8b-instruct" in unavail.answer
    assert "ollama pull" in unavail.answer
    assert cloud_called is False


@pytest.mark.asyncio
async def test_s13_2_ollama_timeout_and_malformed_structured_items_handled_cleanly() -> None:
    png = _sample_png(320, 200)

    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    timeout_provider = OllamaVisionProvider(
        model_name="qwen3-vl:8b-instruct",
        transport=httpx.MockTransport(_timeout_handler),
    )
    engine_no_fb = MultimodalEngine(register_default_local_provider=False)
    engine_no_fb.register_provider(timeout_provider)

    with pytest.raises(MultimodalProviderError, match="timed out"):
        await engine_no_fb.analyze_screenshot(
            prompt="Read window",
            authorized=True,
            screenshot_bytes=png,
        )

    def _malformed_items_handler(_request: httpx.Request) -> httpx.Response:
        payload = {
            "answer": "Button is disabled.",
            "ui_elements": [{"bad_field": 123}, {"role": "button", "label": "Submit"}],
            "error_findings": [{"incomplete": True}],
            "proposed_fixes": ["not-a-dict"],
        }
        return httpx.Response(200, json={"message": {"content": json.dumps(payload)}})

    ok_provider = OllamaVisionProvider(
        model_name="qwen3-vl:8b-instruct",
        transport=httpx.MockTransport(_malformed_items_handler),
    )
    engine_ok = MultimodalEngine(register_default_local_provider=False)
    engine_ok.register_provider(ok_provider)
    res = await engine_ok.analyze_screenshot(
        prompt="Inspect form",
        authorized=True,
        screenshot_bytes=png,
    )
    assert res.answer == "Button is disabled."
    assert len(res.ui_elements) == 1
    assert res.ui_elements[0].label == "Submit"
    assert res.error_findings == ()
    assert res.proposed_fixes == ()
