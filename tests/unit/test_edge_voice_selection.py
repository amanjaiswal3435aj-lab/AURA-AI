from __future__ import annotations

import pytest

from aura.voice.edge_tts_provider import (
    DEFAULT_EDGE_VOICE,
    DEFAULT_EDGE_VOICES,
    select_edge_voice,
)


def test_default_edge_voices_includes_regional_preset() -> None:
    assert "en-IN-NeerjaExpressiveNeural" in DEFAULT_EDGE_VOICES
    assert "en-US-AndrewMultilingualNeural" in DEFAULT_EDGE_VOICES


def test_select_edge_voice_preserves_explicit_voice() -> None:
    assert select_edge_voice("en-US-AndrewMultilingualNeural", "hello") == (
        "en-US-AndrewMultilingualNeural"
    )


def test_select_edge_voice_routes_devanagari_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("AURA_EDGE_ALLOW_REGIONAL", raising=False)
    monkeypatch.delenv("AURA_EDGE_REGIONAL_VOICE", raising=False)
    assert select_edge_voice("default", "नमस्ते अमन") == DEFAULT_EDGE_VOICE

    monkeypatch.setenv("AURA_EDGE_ALLOW_REGIONAL", "1")
    assert select_edge_voice("default", "नमस्ते अमन") == "en-IN-NeerjaExpressiveNeural"

    monkeypatch.setenv("AURA_EDGE_REGIONAL_VOICE", "en-US-AndrewMultilingualNeural")
    assert select_edge_voice("default", "नमस्ते अमन") == "en-US-AndrewMultilingualNeural"
