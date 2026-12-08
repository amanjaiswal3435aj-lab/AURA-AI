"""End-to-end completion tests for Phase 11 Voice Assistant."""

import array
import logging
import sys
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.ui.main_window import MainWindow
from aura.voice.contracts import (
    AudioInputDevice,
    CaptureMode,
    TranscriptionResult,
    VoiceActivityState,
    VoiceConfig,
)
from aura.voice.engine import (
    DefaultAudioCaptureProvider,
    DefaultTextToSpeechProvider,
    VoiceService,
)
from aura.voice.vad import VoiceActivityDetector, WakeWordDetector


class _EchoStt:
    @property
    def is_offline(self) -> bool:
        return True

    async def transcribe(self, audio_bytes: bytes, *, language: str = "en") -> TranscriptionResult:
        return TranscriptionResult(
            text=audio_bytes.decode("utf-8", errors="replace").strip(),
            language=language,
            offline=True,
            confidence=0.98,
        )


def _pcm_chunk(amplitude: int, count: int = 160) -> bytes:
    samples = array.array("h", [amplitude] * count)
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


@pytest.mark.asyncio
async def test_phase11_application_wires_voice_service_and_lifecycle(tmp_path: Path) -> None:
    settings = Settings(data_dir=tmp_path)
    app = Application(settings=settings, logger=logging.getLogger("aura.test.phase11"))
    assert VoiceService in app.registered_service_keys
    assert app.voice_service.config.capture_mode == CaptureMode.PUSH_TO_TALK
    assert app.voice_service.config.wake_word_enabled is False
    assert app.voice_service.config.vad_enabled is False

    await app.start()
    try:
        assert app.voice_service.is_started is True
        assert app.voice_service.state == VoiceActivityState.IDLE
        app.voice_service.push_to_talk_start()
        assert app.voice_service.state == VoiceActivityState.RECORDING
    finally:
        await app.shutdown()

    assert app.voice_service.is_started is False
    assert app.voice_service.state == VoiceActivityState.IDLE


def test_phase11_vad_and_opt_in_wake_word_detection() -> None:
    vad = VoiceActivityDetector(
        energy_threshold=400.0,
        min_speech_chunks=2,
        silence_chunks_to_end=2,
    )
    d0 = vad.process_chunk(_pcm_chunk(50))
    assert d0.is_speech is False
    assert d0.speech_started is False

    d1 = vad.process_chunk(_pcm_chunk(1200))
    assert d1.is_speech is True
    assert d1.speech_started is False

    d2 = vad.process_chunk(_pcm_chunk(1200))
    assert d2.is_speech is True
    assert d2.speech_started is True
    assert vad.in_speech is True

    d3 = vad.process_chunk(_pcm_chunk(20))
    assert d3.speech_ended is False
    d4 = vad.process_chunk(_pcm_chunk(20))
    assert d4.speech_ended is True
    assert vad.in_speech is False

    wake = WakeWordDetector(wake_word="hey aura", enabled=False)
    blocked = wake.check_transcript("Hey AURA open my notes")
    assert blocked.triggered is False

    wake.set_enabled(True)
    matched = wake.check_transcript("Hey AURA, summarize project status")
    assert matched.triggered is True
    assert matched.command_text == "summarize project status"

    no_match = wake.check_transcript("summarize project status")
    assert no_match.triggered is False


@pytest.mark.asyncio
async def test_phase11_complete_ptt_transcript_and_spoken_response_flow() -> None:
    _ensure_qapp()

    mics = (AudioInputDevice(device_id="mic-main", name="Primary Mic", is_default=True),)
    capture = DefaultAudioCaptureProvider(devices=mics)
    tts = DefaultTextToSpeechProvider(voices=("default", "local-en"))
    svc = VoiceService(
        VoiceConfig(tts_voice="local-en"),
        capture_provider=capture,
        stt_provider=_EchoStt(),
        tts_provider=tts,
    )

    class _AppStub:
        voice_service = svc

    class _BridgeStub:
        is_running = False
        application = _AppStub()

    win = MainWindow(_BridgeStub(), enable_tray=False)  # type: ignore[arg-type]
    win._attach_voice_service_if_available()
    assert win.chat_workspace.voice_controls.is_available is True

    captured_transcripts: list[str] = []
    win.chat_workspace.voice_controls.transcript_received.connect(captured_transcripts.append)

    win._on_voice_ptt_pressed()
    assert win.chat_workspace.voice_controls.is_recording is True
    capture.push_audio_chunk(b"summarize project status")

    transcript = await svc.push_to_talk_stop_and_transcribe()
    win.chat_workspace.voice_controls.deliver_transcript(transcript.text)
    assert captured_transcripts == ["summarize project status"]
    assert "summarize project status" in win.chat_workspace._input.toPlainText()

    win._on_voice_vad_toggled(True)
    assert svc.config.vad_enabled is True
    assert svc.config.capture_mode == CaptureMode.VAD
    win._on_voice_vad_toggled(False)
    assert svc.config.vad_enabled is False
    assert svc.config.capture_mode == CaptureMode.PUSH_TO_TALK

    win.chat_workspace.voice_controls._on_tts_clicked(True)
    assert win.chat_workspace.voice_controls.speak_if_enabled("All Phase 11 checks pass.") is True
    await svc.speak_response("All Phase 11 checks pass.")
    assert tts.spoken_history == [("local-en", "All Phase 11 checks pass.")]

    win._on_voice_interrupt()
    win.close()
