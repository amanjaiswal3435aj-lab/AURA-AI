"""Section 10 tests: offline TTS fallback, chunker, barge-in, STT/UI disable, Orb & Reflex."""

from __future__ import annotations

import builtins
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from aura.routing.hybrid_router import RouteTarget
from aura.routing.reflex_router import ReflexRouter, ReflexTier
from aura.tools.exceptions import ToolExecutionError
from aura.tools.media_performance import LocalPyttsx3Backend, ReadAloudTtsInput, ReadAloudTtsTool
from aura.ui.widgets.companion_orb import CompanionOrbWidget, OrbState
from aura.ui.widgets.voice_controls import VoiceControlsWidget
from aura.voice.desktop_backend import DesktopVoiceBackend
from aura.voice.edge_tts_provider import EdgeTtsOnlineProvider, select_edge_voice
from aura.voice.hybrid_tts import HybridTtsProvider
from aura.voice.providers import (
    FasterWhisperSttAdapter,
    LocalTtsAdapter,
    SoundDeviceCaptureAdapter,
)
from aura.voice.streaming_tts import QueuedTtsStreamer, SentenceStreamChunker
from aura.voice.supertonic_tts_provider import (
    SupertonicOfflineTtsProvider,
    select_supertonic_lang,
    select_supertonic_voice,
)


def _qt_app() -> QApplication:
    return QApplication.instance() or QApplication([])


# ---------------------------------------------------------------------------
# 10.1 Offline TTS (pyttsx3 / supertonic / edge-tts) & graceful fallback
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s10_1_offline_tts_voice_selection_and_graceful_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Voice selection helpers across Edge and Supertonic
    assert select_edge_voice("default", "Hello") == "en-US-AvaMultilingualNeural"
    assert (
        select_edge_voice("en-US-BrianMultilingualNeural", "Hi") == "en-US-BrianMultilingualNeural"
    )
    monkeypatch.delenv("AURA_SUPERTONIC_VOICE", raising=False)
    assert select_supertonic_voice("M2") == "M2"
    assert select_supertonic_voice("en-US-AvaMultilingualNeural", default_voice="F2") == "F2"
    monkeypatch.setenv("AURA_SUPERTONIC_VOICE", "M3")
    assert select_supertonic_voice("en-US-AvaMultilingualNeural", default_voice="F2") == "M3"
    monkeypatch.delenv("AURA_SUPERTONIC_VOICE", raising=False)
    assert select_supertonic_lang("नमस्ते दुनिया") == "hi"
    assert select_supertonic_lang("Hello world") == "en"

    # LocalTtsAdapter falls back gracefully when pyttsx3 is unavailable or broken
    monkeypatch.setattr("aura.voice.providers.is_package_available", lambda _name: False)
    local_tts = LocalTtsAdapter(use_system_backend=True)
    assert tuple(local_tts.list_voices()) == ("default", "local-sapi")
    await local_tts.speak("Offline fallback speech.", voice="local-sapi")
    assert local_tts.spoken_items == [("local-sapi", "Offline fallback speech.")]

    # Supertonic falls back to LocalTtsAdapter when supertonic package/model is unavailable
    monkeypatch.setattr(
        "aura.voice.supertonic_tts_provider.is_package_available",
        lambda _name: False,
    )
    fallback_local = LocalTtsAdapter(use_system_backend=False)
    supertonic = SupertonicOfflineTtsProvider(
        model_dir=tmp_path / "missing_model",
        fallback_provider=fallback_local,
    )
    await supertonic.speak("Fallback from Supertonic works.", voice="F1")
    assert fallback_local.spoken_items == [("default", "Fallback from Supertonic works.")]

    # HybridTtsProvider falls back from failing EdgeTtsOnlineProvider to offline provider
    monkeypatch.setattr("aura.voice.edge_tts_provider.is_package_available", lambda _name: False)
    edge = EdgeTtsOnlineProvider()
    hybrid = HybridTtsProvider(
        offline_provider=supertonic,
        online_provider=edge,
        mode="auto",
        connectivity_probe=lambda: True,
    )
    await hybrid.speak("Hybrid fallback works cleanly.")
    assert hybrid.last_decision is not None
    assert hybrid.last_decision.backend == "offline"
    assert hybrid.last_decision.reason == "online_failed_fallback"
    assert len(fallback_local.spoken_items) == 2

    # ReadAloudTtsTool synthesizes approved notes and wraps missing pyttsx3 in ToolExecutionError
    note = tmp_path / "brief.md"
    note.write_text("# Briefing\n\nAll local checks are green.\n", encoding="utf-8")

    class _StubTts:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str | None]] = []

        def synthesize(
            self,
            text: str,
            *,
            output_audio_path: Path | None = None,
            rate_wpm: int = 185,
            voice_hint: str | None = None,
        ) -> str:
            self.calls.append((text, voice_hint))
            return str(output_audio_path) if output_audio_path else "spoken_aloud"

    stub = _StubTts()
    tool = ReadAloudTtsTool([tmp_path], stub)
    out = await tool.execute(ReadAloudTtsInput(source_path=str(note), voice_hint="Zira"))
    assert out.output_target == "spoken_aloud"
    assert stub.calls[0][1] == "Zira"

    real_import = builtins.__import__

    def _block_pyttsx3(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "pyttsx3":
            raise ImportError("simulated missing pyttsx3")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _block_pyttsx3)
    with pytest.raises(ToolExecutionError, match="pyttsx3"):
        LocalPyttsx3Backend().synthesize("Test missing driver")


# ---------------------------------------------------------------------------
# 10.2 Streaming chunker (sentence boundaries, abbreviations, versions)
# ---------------------------------------------------------------------------
def test_s10_2_streaming_chunker_abbreviations_versions_and_flush() -> None:
    chunker = SentenceStreamChunker(min_sentence_chars=12, first_sentence_min_chars=10)

    emitted: list[str] = []
    deltas = [
        "<think>hidden chain of thought</think>",
        "Dr. Smith upgraded ",
        "AURA to v1.2.0 ",
        "using e.g. Python 3.14 in the U.S.A. today. ",
        "Everything passed! ",
        "Check ```print('code')```",
    ]
    for d in deltas:
        emitted.extend(chunker.push(d))
    emitted.extend(chunker.flush())

    assert len(emitted) == 3
    assert "Dr. Smith" in emitted[0]
    assert "v1.2.0" in emitted[0]
    assert "3.14" in emitted[0]
    assert "U.S.A. today." in emitted[0]
    assert "hidden chain" not in " ".join(emitted)
    assert emitted[1] == "Everything passed!"
    assert emitted[2] == "Check Code snippet omitted."

    # flush() alone must not shatter version numbers or decimals into fragments
    c2 = SentenceStreamChunker()
    assert c2.push("Released v1.2.0 with pi=3.14 today") == []
    flushed = c2.flush()
    assert flushed == ["Released v1.2.0 with pi=3.14 today"]


# ---------------------------------------------------------------------------
# 10.3 Barge-in queue (immediate playback interruption & epoch cancellation)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s10_3_barge_in_queue_immediate_interruption_and_epoch_guard() -> None:
    started = threading.Event()
    stopped = threading.Event()
    spoken: list[str] = []
    states: list[str] = []

    def _speak_fn(text: str, _voice: str, _is_private: bool) -> None:
        spoken.append(text)
        if text == "First long utterance.":
            started.set()
            stopped.wait(timeout=2.0)

    def _stop_fn() -> None:
        stopped.set()

    streamer = QueuedTtsStreamer(_speak_fn, _stop_fn, on_state_change=states.append)
    try:
        e1 = streamer.enqueue("First long utterance.", voice="F1")
        streamer.enqueue("Second queued utterance must be dropped.", voice="F1")
        streamer.enqueue("Third queued utterance must be dropped.", voice="F1")

        assert started.wait(timeout=1.5)
        t0 = time.monotonic()
        streamer.interrupt()
        elapsed = time.monotonic() - t0

        assert elapsed < 0.5
        assert stopped.is_set()
        assert streamer.epoch > e1
        assert streamer.wait_idle(timeout_s=1.5)
        assert spoken == ["First long utterance."]
        assert "interrupted" in states
    finally:
        streamer.shutdown()

    # DesktopVoiceBackend RMS barge-in interrupts active speaking immediately
    class _BlockingTts:
        def __init__(self) -> None:
            self.stop_calls = 0
            self.ev = threading.Event()

        async def speak(
            self, text: str, *, voice: str = "default", is_private: bool = False
        ) -> None:
            self.ev.wait(timeout=0.05)

        def stop_speaking(self) -> None:
            self.stop_calls += 1
            self.ev.set()

    stub_tts = _BlockingTts()
    backend = DesktopVoiceBackend(tts_provider=stub_tts)
    try:
        backend.set_speaking_state_for_barge_in(True)
        interrupted = any(backend.observe_audio_energy(0.45, vad_active=True) for _ in range(5))
        assert interrupted is True
        assert stub_tts.stop_calls >= 1
    finally:
        backend.shutdown_stream()

    # HybridTtsProvider must not fall back to offline speech after stop_speaking()
    offline_stub = LocalTtsAdapter(use_system_backend=False)

    class _AbortingOnline:
        async def speak(self, text: str, **kwargs: Any) -> None:
            hybrid_guard.stop_speaking()
            raise RuntimeError("cancelled by barge-in")

        def stop_speaking(self) -> None:
            return None

    hybrid_guard = HybridTtsProvider(
        offline_provider=offline_stub,
        online_provider=_AbortingOnline(),
        mode="auto",
        connectivity_probe=lambda: True,
    )
    await hybrid_guard.speak("Do not speak after barge-in.")
    assert offline_stub.spoken_items == []


# ---------------------------------------------------------------------------
# 10.4 STT optional extras & clean UI disabling without backend
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s10_4_stt_optional_extras_and_voice_ui_clean_disabling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("aura.voice.providers.is_package_available", lambda _name: False)

    capture = SoundDeviceCaptureAdapter()
    devices = capture.list_input_devices()
    assert len(devices) == 1
    assert devices[0].device_id == "default"
    assert "not installed" in devices[0].name.lower()

    stt = FasterWhisperSttAdapter(model_size="base")
    res_raw = await stt.transcribe(b"\x00\x01" * 160)
    assert res_raw.text == ""
    assert res_raw.offline is True
    assert res_raw.confidence == 0.0

    # UI controls stay cleanly disabled when no voice backend is attached
    _qt_app()
    widget = VoiceControlsWidget(backend=None)
    try:
        assert widget.is_available is False
        assert widget._mic_button.isEnabled() is False
        assert widget._tts_button.isEnabled() is False
        assert widget._ptt_button.isEnabled() is False
        assert widget._interrupt_button.isEnabled() is False
        assert widget._mic_combo.isEnabled() is False
        assert widget._voice_combo.isEnabled() is False
        assert widget._vad_checkbox.isEnabled() is False
        assert widget._wake_word_checkbox.isEnabled() is False
        assert "disabled" in widget.status_text.lower()
        assert "disabled" in widget._ptt_button.toolTip().lower()
        assert widget.speak_if_enabled("Ignored") is False

        class _NoopBackend:
            def start_listening(self) -> None:
                return None

            def stop_listening(self) -> None:
                return None

            def speak(self, text: str) -> None:
                return None

        widget.set_backend(_NoopBackend())
        assert widget.is_available is True
        assert widget._mic_button.isEnabled() is True
        assert widget._ptt_button.isEnabled() is True
        assert widget._interrupt_button.isEnabled() is True

        # Detaching backend cleanly disables all controls again
        widget.set_backend(None)
        assert widget.is_available is False
        assert widget._mic_button.isEnabled() is False
        assert widget._ptt_button.isEnabled() is False
    finally:
        widget.close()


# ---------------------------------------------------------------------------
# 10.5 Companion Orb state transitions & Reflex Router fast-path routing
# ---------------------------------------------------------------------------
def test_s10_5_companion_orb_state_transitions_and_reflex_router_fast_path() -> None:
    _qt_app()
    orb = CompanionOrbWidget(is_dark=True)
    try:
        orb.show()
        assert orb.state is OrbState.IDLE
        assert orb.is_animating is False

        for target_state, expected_anim in (
            ("LISTENING", True),
            (OrbState.THINKING, True),
            (OrbState.SPEAKING, True),
            (OrbState.INTERRUPTED, False),
            (OrbState.IDLE, False),
        ):
            orb.set_state(target_state)
            expected_enum = (
                target_state
                if isinstance(target_state, OrbState)
                else OrbState(target_state.lower())
            )
            assert orb.state is expected_enum
            assert orb.is_animating is expected_anim

        # Speaking cadence responds in normal mode and zeroes in private mode
        orb.set_state(OrbState.SPEAKING)
        assert orb.set_cadence_level(0.8) > 0.0
        orb.set_private_mode(True)
        assert orb.cadence_energy == 0.0
        assert orb.set_cadence_level(0.9) == 0.0

        orb.hide()
        assert orb.is_animating is False
    finally:
        orb.close()

    router = ReflexRouter(cloud_enabled=True)

    # Fast-path local reflex for short conversational query
    fast = router.decide("What time is it right now?", is_online=True)
    assert fast.tier is ReflexTier.REFLEX
    assert fast.target is RouteTarget.LOCAL_OLLAMA
    assert fast.reason == "fast_local_reflex"
    assert fast.escalated is False
    assert fast.acknowledgment

    # Coder specialization stays local
    coder = router.decide("Debug this Python pytest traceback for me", is_online=True)
    assert coder.tier is ReflexTier.CODER
    assert coder.target is RouteTarget.LOCAL_OLLAMA

    # Vision specialization routes to local VL model
    vision = router.decide("What is on my screen?", is_online=True, has_image=True)
    assert vision.tier is ReflexTier.VISION
    assert vision.target is RouteTarget.LOCAL_OLLAMA

    # Privacy-sensitive prompt never escalates to cloud even when complex and online
    priv = router.decide(
        "Architect a detailed strategy to store my bank password and api key safely",
        is_online=True,
    )
    assert priv.is_private is True
    assert priv.target is RouteTarget.LOCAL_OLLAMA
    assert priv.escalated is False
    assert priv.reason == "privacy_gate_local_only"

    # Complex non-private prompt escalates to cloud when online
    cloud = router.decide(
        "Architect a distributed benchmark plan and compare in detail across topologies",
        is_online=True,
    )
    assert cloud.tier is ReflexTier.CLOUD
    assert cloud.target is RouteTarget.CLOUD
    assert cloud.escalated is True
