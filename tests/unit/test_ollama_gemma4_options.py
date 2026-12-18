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
        model_id="gemma4:12b",
        messages=(Message(role=MessageRole.USER, content="hi"),),
        parameters=GenerationParameters(),
        stream=False,
    )
    assert "options" not in body
    assert "think" not in body


def test_ollama_payload_emits_num_ctx_and_think_when_set() -> None:
    provider = OllamaProvider(OllamaProviderConfig(num_ctx=4096))
    body = provider._build_chat_payload(
        model_id="gemma4:12b",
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
    assert DEFAULT_OFFLINE_MODEL == "gemma4:12b"
    assert DEFAULT_UI_PRESET_MODELS[0] == "gemma4:12b"

    s_default = Settings(_env_file=None)
    assert s_default.to_ollama_config().num_ctx is None

    s_capped = Settings(_env_file=None, ollama_num_ctx=4096)
    assert s_capped.to_ollama_config().num_ctx == 4096


def test_voice_prompt_enforces_latest_message_script_without_bleed() -> None:
    assert "Theek hai" not in AURA_MULTILINGUAL_VOICE_PROMPT
    assert "latest message" in AURA_MULTILINGUAL_VOICE_PROMPT.lower()