from __future__ import annotations

import pytest
from pydantic import ValidationError

from aura.ai.contracts import GenerationParameters, Message, MessageRole
from aura.ai.providers.ollama.config import OllamaProviderConfig
from aura.ai.providers.ollama.provider import OllamaProvider
from aura.core.config import DEFAULT_OFFLINE_MODEL, DEFAULT_UI_PRESET_MODELS, Settings
from aura.voice.sanitizer import AURA_MULTILINGUAL_VOICE_PROMPT


def test_ollama_payload_omits_unset_num_ctx_and_think() -> None:
    provider = OllamaProvider(OllamaProviderConfig())
    body = provider._build_chat_payload(
        model_id="qwen3-vl:8b-instruct",
        messages=(Message(role=MessageRole.USER, content="hi"),),
        parameters=GenerationParameters(),
        stream=False,
    )
    assert "options" not in body
    assert "think" not in body


def test_ollama_payload_emits_num_ctx_and_think_when_set() -> None:
    provider = OllamaProvider(OllamaProviderConfig(num_ctx=4096))
    body = provider._build_chat_payload(
        model_id="qwen3-vl:8b-instruct",
        messages=(Message(role=MessageRole.USER, content="hi"),),
        parameters=GenerationParameters(temperature=0.2, think=False),
        stream=True,
    )
    assert body["options"] == {"temperature": 0.2, "num_ctx": 4096}
    assert body["think"] is False


def test_ollama_config_rejects_out_of_range_num_ctx() -> None:
    with pytest.raises(ValidationError):
        OllamaProviderConfig(num_ctx=128)


def test_settings_wires_ollama_num_ctx_and_gemma4_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AURA_OLLAMA_NUM_CTX", raising=False)
    monkeypatch.delenv("AURA_OFFLINE_FALLBACK_MODEL", raising=False)
    assert DEFAULT_OFFLINE_MODEL == "qwen3-vl:8b-instruct"
    assert DEFAULT_UI_PRESET_MODELS[0] == "qwen3-vl:8b-instruct"

    s_default = Settings(_env_file=None)
    assert s_default.to_ollama_config().num_ctx is None

    s_capped = Settings(_env_file=None, ollama_num_ctx=4096)
    assert s_capped.to_ollama_config().num_ctx == 4096


def test_voice_prompt_enforces_latest_message_script_without_bleed() -> None:
    assert "Theek hai" not in AURA_MULTILINGUAL_VOICE_PROMPT
    assert "latest message" in AURA_MULTILINGUAL_VOICE_PROMPT.lower()


@pytest.mark.asyncio
async def test_ollama_vision_provider_gemma4_defaults() -> None:
    import json
    from types import SimpleNamespace

    import httpx

    from aura.multimodal.providers import OllamaVisionProvider

    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"message": {"content": "Desktop editor visible."}})

    provider = OllamaVisionProvider(transport=httpx.MockTransport(_handler))
    assert provider.spec.model_name == "qwen3-vl:8b-instruct"
    assert provider._timeout == 180.0

    req = SimpleNamespace(request_id="req-1", prompt="Describe this screenshot.")
    resp = await provider.analyze(req, b"\x89PNG\r\n\x1a\n")
    assert resp.answer == "Desktop editor visible."
    assert captured["body"]["model"] == "qwen3-vl:8b-instruct"
    assert captured["body"]["think"] is False
    assert captured["body"]["options"] == {"num_ctx": 4096}


@pytest.mark.asyncio
async def test_ollama_vision_extractor_passes_think_false_and_num_ctx(tmp_path) -> None:
    import json

    import httpx

    from aura.knowledge.extractors import OllamaVisionImageExtractor

    captured: dict = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content.decode("utf-8"))
        return httpx.Response(200, json={"message": {"content": "Extracted diagram text"}})

    img = tmp_path / "shot.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)

    extractor = OllamaVisionImageExtractor(
        model="qwen3-vl:8b-instruct",
        transport=httpx.MockTransport(_handler),
    )
    assert extractor._timeout == 120.0
    try:
        result = await extractor.extract_image_text(img, width=1024, height=640)
    finally:
        await extractor.aclose()

    assert result == ("Extracted diagram text", "ollama_vision:qwen3-vl:8b-instruct")
    assert captured["body"]["think"] is False
    assert captured["body"]["options"] == {"num_ctx": 4096}


def test_settings_to_knowledge_config_wires_vision_options() -> None:
    s = Settings(_env_file=None, knowledge_vision_model="qwen3-vl:8b-instruct", ollama_num_ctx=4096)
    kc = s.to_knowledge_config()
    assert kc.vision_model == "qwen3-vl:8b-instruct"
    assert kc.ollama_num_ctx == 4096
    assert kc.vision_timeout_seconds == s.ollama_read_timeout_seconds

