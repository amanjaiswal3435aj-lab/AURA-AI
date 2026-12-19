from __future__ import annotations

import asyncio

from aura.voice import (
    EdgeTtsOnlineProvider,
    HybridTtsProvider,
    SupertonicOfflineTtsProvider,
    TextToSpeechProvider,
    clean_text_for_tts,
    select_edge_voice,
    select_supertonic_lang,
    select_supertonic_voice,
)


class _StubTts:
    def __init__(self, label: str, fail: bool = False) -> None:
        self.label = label
        self.fail = fail
        self.spoken: list[str] = []
        self.voices_used: list[str] = []

    def list_voices(self) -> list[str]:
        return [f"{self.label}-default"]

    async def speak(
        self,
        text: str,
        *,
        voice: str = "default",
        rate: int = 175,
        volume: float = 1.0,
    ) -> None:
        if self.fail:
            raise RuntimeError("simulated network error")
        self.spoken.append(text)
        self.voices_used.append(voice)

    def stop_speaking(self) -> None:
        pass


def test_clean_text_for_tts_strips_markdown_and_thinking() -> None:
    raw = "**Ready** `AURA` 16 GB 2x <think>internal reasoning</think> https://example.com"
    cleaned = clean_text_for_tts(raw)
    assert "internal reasoning" not in cleaned
    assert "16 gigabytes" in cleaned
    assert "2 times" in cleaned
    assert "https://" not in cleaned
    assert "*" not in cleaned
    assert "`" not in cleaned


def test_edge_tts_provider_protocol_and_language_voice_selection() -> None:
    provider = EdgeTtsOnlineProvider()
    assert isinstance(provider, TextToSpeechProvider)
    assert select_edge_voice("default", "Hey Aman, AURA is ready.") == "en-US-AvaMultilingualNeural"
    assert (
        select_edge_voice("default", "नमस्ते, मैं आपकी मदद के लिए तैयार हूँ।")
        == "en-US-AvaMultilingualNeural"
    )
    assert (
        select_edge_voice("en-US-AndrewMultilingualNeural", "Hello")
        == "en-US-AndrewMultilingualNeural"
    )


def test_supertonic_provider_protocol_selection_and_fallback() -> None:
    fallback = _StubTts("sapi-fallback")
    provider = SupertonicOfflineTtsProvider(
        model_dir="models/__nonexistent_supertonic__",
        fallback_provider=fallback,
    )
    assert isinstance(provider, TextToSpeechProvider)
    assert select_supertonic_lang("Hello Aman") == "en"
    assert select_supertonic_lang("नमस्ते अमन") == "hi"
    assert select_supertonic_voice("en-US-AvaMultilingualNeural") == "F1"
    assert select_supertonic_voice("M3") == "M3"

    asyncio.run(provider.speak("Fallback check", voice="en-US-AvaMultilingualNeural"))
    assert fallback.spoken == ["Fallback check"]
    assert fallback.voices_used == ["default"]


def test_hybrid_tts_privacy_gate_and_fallback() -> None:
    offline = _StubTts("offline")
    online = _StubTts("online")
    provider = HybridTtsProvider(
        offline_provider=offline,
        online_provider=online,
        connectivity_probe=lambda: True,
    )
    assert isinstance(provider, TextToSpeechProvider)

    asyncio.run(provider.speak("Private note 4 GB", is_private=True))
    assert provider.last_decision is not None
    assert provider.last_decision.backend == "offline"
    assert provider.last_decision.reason == "privacy_gate"
    assert offline.spoken[-1] == "Private note 4 gigabytes"

    asyncio.run(provider.speak("Public hello"))
    assert provider.last_decision.backend == "online"
    assert online.spoken[-1] == "Public hello"

    online.fail = True
    asyncio.run(provider.speak("Fallback check"))
    assert provider.last_decision.backend == "offline"
    assert provider.last_decision.reason == "online_failed_fallback"
    assert offline.spoken[-1] == "Fallback check"
