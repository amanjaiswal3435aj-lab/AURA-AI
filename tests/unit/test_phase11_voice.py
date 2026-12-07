"""Unit tests for Phase 11 push-to-talk VoiceService and contracts."""

import pytest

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


class _SampleSTT:
    @property
    def is_offline(self) -> bool:
        return True

    async def transcribe(self, audio_bytes: bytes, *, language: str = "en") -> TranscriptionResult:
        _ = language
        return TranscriptionResult(
            text=audio_bytes.decode("utf-8", errors="replace").strip(),
            language="en",
            offline=True,
            confidence=0.99,
        )


@pytest.mark.asyncio
async def test_phase11_push_to_talk_wake_word_opt_in_and_interruption() -> None:
    mics = (
        AudioInputDevice(device_id="mic-0", name="Built-in Mic", is_default=True),
        AudioInputDevice(device_id="mic-1", name="USB Headset Mic", is_default=False),
    )
    capture = DefaultAudioCaptureProvider(devices=mics)
    tts = DefaultTextToSpeechProvider(voices=("default", "aria-offline"))
    svc = VoiceService(
        VoiceConfig(),
        capture_provider=capture,
        stt_provider=_SampleSTT(),
        tts_provider=tts,
    )

    snap0 = svc.snapshot()
    assert snap0.capture_mode == CaptureMode.PUSH_TO_TALK
    assert snap0.wake_word_enabled is False
    assert snap0.state == VoiceActivityState.IDLE
    assert len(snap0.available_microphones) == 2

    svc.select_microphone("mic-1")
    svc.set_voice("aria-offline")
    assert svc.config.selected_microphone_id == "mic-1"
    assert svc.config.tts_voice == "aria-offline"

    svc.push_to_talk_start()
    assert svc.state == VoiceActivityState.RECORDING
    capture.push_audio_chunk(b"open notes ")
    capture.push_audio_chunk(b"please")
    assert svc.snapshot().buffered_audio_bytes == 17

    transcript = await svc.push_to_talk_stop_and_transcribe()
    assert transcript.text == "open notes please"
    assert svc.state == VoiceActivityState.IDLE

    await svc.speak_response("Opening your notes now.")
    assert tts.spoken_history == [("aria-offline", "Opening your notes now.")]

    svc.set_wake_word_enabled(True)
    assert svc.config.wake_word_enabled is True
    assert svc.config.capture_mode == CaptureMode.WAKE_WORD
    svc.set_wake_word_enabled(False)
    assert svc.config.wake_word_enabled is False
    assert svc.config.capture_mode == CaptureMode.PUSH_TO_TALK

    svc.push_to_talk_start()
    svc.interrupt()
    assert svc.state == VoiceActivityState.INTERRUPTED
