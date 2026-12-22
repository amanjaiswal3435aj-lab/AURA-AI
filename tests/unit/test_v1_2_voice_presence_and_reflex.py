"""Unit tests for v1.2.0 streaming TTS, barge-in queue, reflex router, and Companion Orb."""

from __future__ import annotations

import os
import threading
import time

from aura.routing.hybrid_router import HybridModelRouter, RouteTarget
from aura.routing.reflex_router import (
    DEFAULT_CODER_LOCAL_MODEL,
    DEFAULT_REFLEX_LOCAL_MODEL,
    DEFAULT_VISION_LOCAL_MODEL,
    ReflexRouter,
    ReflexTier,
    detect_prompt_script,
    select_available_model,
)
from aura.voice.desktop_backend import DesktopVoiceBackend
from aura.voice.streaming_tts import QueuedTtsStreamer, SentenceStreamChunker


def _ensure_qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_sentence_stream_chunker_skips_think_and_code_blocks() -> None:
    chunker = SentenceStreamChunker(first_sentence_min_chars=8, min_sentence_chars=10)
    emitted: list[str] = []
    deltas = [
        "<think>internal reasoning step.",
        " ignore me.</think>",
        "First sentence ready! ",
        "Here is ```python\nprint('hi')\n``` ",
        "Second sentence done.",
    ]
    for d in deltas:
        emitted.extend(chunker.push(d))
    emitted.extend(chunker.flush())

    joined = " ".join(emitted)
    assert "internal reasoning" not in joined
    assert "print" not in joined
    assert "First sentence ready!" in emitted[0]
    assert any("Second sentence done." in s for s in emitted)


def test_sentence_stream_chunker_preserves_decimals_and_abbreviations() -> None:
    chunker = SentenceStreamChunker(first_sentence_min_chars=8, min_sentence_chars=8)
    emitted = chunker.push("Dr. Smith checked v1.2.0 in 0.8 seconds. ")
    emitted.extend(chunker.flush())
    assert len(emitted) == 1
    assert "Dr. Smith" in emitted[0]
    assert "0.8" in emitted[0]


def test_queued_tts_streamer_plays_fifo_and_interrupts_stale_jobs() -> None:
    spoken: list[tuple[str, str, bool]] = []
    started = threading.Event()
    release = threading.Event()
    stopped = threading.Event()
    states: list[str] = []

    def _speak(text: str, voice: str, is_private: bool) -> None:
        spoken.append((text, voice, is_private))
        if text == "First":
            started.set()
            release.wait(timeout=1.5)

    def _stop() -> None:
        stopped.set()
        release.set()

    streamer = QueuedTtsStreamer(_speak, _stop, on_state_change=states.append)
    try:
        streamer.enqueue("First", voice="v1", is_private=False)
        assert started.wait(timeout=1.0)
        streamer.enqueue("Second stale", voice="v1", is_private=False)
        streamer.interrupt()
        assert stopped.is_set()
        assert streamer.wait_idle(timeout_s=1.0)
        assert all(item[0] != "Second stale" for item in spoken)
        assert "interrupted" in states
    finally:
        streamer.shutdown()


def test_desktop_backend_streaming_tts_and_barge_in() -> None:
    class _StubProvider:
        def __init__(self) -> None:
            self.calls: list[tuple[str, bool]] = []
            self.stopped = 0

        async def speak(
            self,
            text: str,
            *,
            voice: str = "default",
            is_private: bool = False,
        ) -> None:
            _ = voice
            self.calls.append((text, is_private))

        def stop_speaking(self) -> None:
            self.stopped += 1

    stub = _StubProvider()
    backend = DesktopVoiceBackend(tts_provider=stub, voice_mode="offline")
    try:
        backend.begin_speech_stream()
        backend.push_speech_delta("Hello Aman! ", is_private=True)
        backend.push_speech_delta("System is ready now.", is_private=True)
        backend.finish_speech_stream(is_private=True)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and len(stub.calls) < 2:
            time.sleep(0.02)
        assert len(stub.calls) >= 1
        assert all(flag is True for _, flag in stub.calls)
        backend.interrupt_speech()
        assert stub.stopped >= 1
    finally:
        backend.shutdown_stream()


def test_desktop_backend_voice_service_ptt_and_barge_in_rms() -> None:
    class _StubVoiceService:
        def __init__(self) -> None:
            self.started = False
            self.transcribed = False

        def push_to_talk_start(self) -> None:
            self.started = True

        async def push_to_talk_stop_and_transcribe(self):
            self.transcribed = True
            return type("Res", (), {"text": "hello aura"})()

    class _StubTts:
        def __init__(self) -> None:
            self.stopped = 0

        async def speak(self, text: str, *, voice: str = "default", is_private: bool = False):
            _ = (text, voice, is_private)

        def stop_speaking(self) -> None:
            self.stopped += 1

    svc = _StubVoiceService()
    got: list[str] = []
    backend = DesktopVoiceBackend(
        voice_service=svc,
        on_transcript=got.append,
        tts_provider=_StubTts(),
        voice_mode="offline",
    )
    try:
        backend.start_listening()
        assert svc.started is True
        backend.stop_listening()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and not got:
            time.sleep(0.02)
        assert got == ["hello aura"]

        backend.set_speaking_state_for_barge_in(True)
        assert backend.observe_audio_energy(0.2) is False
        assert backend.observe_audio_energy(0.2) is True
    finally:
        backend.shutdown_stream()


def test_reflex_router_tiers_privacy_and_script_matching() -> None:
    router = ReflexRouter(cloud_enabled=True)

    r_fast = router.decide("What time is it?", is_online=True)
    assert r_fast.tier is ReflexTier.REFLEX
    assert r_fast.target is RouteTarget.LOCAL_OLLAMA
    assert r_fast.model == DEFAULT_REFLEX_LOCAL_MODEL
    assert detect_prompt_script("What time is it?") == "en"

    r_code = router.decide("Debug this python traceback in pytest", is_online=False)
    assert r_code.tier is ReflexTier.CODER
    assert r_code.model == DEFAULT_CODER_LOCAL_MODEL

    r_vis = router.decide("Look at this screenshot and explain the error", is_online=True)
    assert r_vis.tier is ReflexTier.VISION
    assert r_vis.model == DEFAULT_VISION_LOCAL_MODEL

    r_priv = router.decide("Rotate my bank password token urgently", is_online=True)
    assert r_priv.target is RouteTarget.LOCAL_OLLAMA
    assert r_priv.is_private is True
    assert r_priv.escalated is False

    r_hi = router.decide("मेरी बैटरी चेक करो", is_online=False)
    assert detect_prompt_script("मेरी बैटरी चेक करो") == "hi"
    assert r_hi.acknowledgment == "अभी देख रहा हूँ।"

    r_hg = router.decide("Bhai mera python code check karo", is_online=False)
    assert detect_prompt_script("Bhai mera python code check karo") == "hinglish"
    assert "kar raha hoon" in r_hg.acknowledgment

    chosen = select_available_model("gemma3:4b", ("qwen2.5-coder:7b", "llama3.2:3b"))
    assert chosen == "qwen2.5-coder:7b"

    hybrid = HybridModelRouter(cloud_enabled=True)
    tiered = hybrid.decide_tiered("Check RAM usage", is_online=False)
    assert tiered.tier is ReflexTier.REFLEX


def test_companion_orb_states_and_idle_timer_stop() -> None:
    _ensure_qapp()
    from aura.ui.widgets.companion_orb import CompanionOrbWidget, OrbState

    orb = CompanionOrbWidget(is_dark=True)
    try:
        assert orb.state is OrbState.IDLE
        assert orb.is_animating is False
        orb.show()
        orb.set_state(OrbState.SPEAKING, detail="Reply")
        assert orb.is_animating is True
        assert "Speaking" in orb.status_label
        orb.set_state(OrbState.IDLE)
        assert orb.is_animating is False
        orb.apply_theme(False)
    finally:
        orb.close()
        orb.deleteLater()
