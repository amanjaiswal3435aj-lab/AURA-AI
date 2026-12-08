"""Unit tests for Phase 11C optional audio, offline STT, and local TTS adapters."""

import wave

import pytest

from aura.voice.contracts import AudioInputDevice, VoiceConfig
from aura.voice.engine import VoiceService
from aura.voice.providers import (
    FasterWhisperSttAdapter,
    LocalTtsAdapter,
    SoundDeviceCaptureAdapter,
    pcm16_to_wav_buffer,
)


def test_pcm16_to_wav_buffer_produces_valid_wav_header() -> None:
    wav_buf = pcm16_to_wav_buffer(b"\x00\x00" * 160, sample_rate=16000, channels=1)
    with wave.open(wav_buf, "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        assert wf.getnframes() == 160


@pytest.mark.asyncio
async def test_phase11c_adapters_fallback_and_voice_service_integration() -> None:
    mics = (AudioInputDevice(device_id="0", name="Array Mic", is_default=True),)
    capture = SoundDeviceCaptureAdapter(devices=mics)
    stt = FasterWhisperSttAdapter(model_size="base")
    tts = LocalTtsAdapter(voices=("default", "windows-zira"), use_system_backend=False)

    assert stt.is_offline is True
    assert list(tts.list_voices()) == ["default", "windows-zira"]

    svc = VoiceService(
        VoiceConfig(tts_voice="windows-zira"),
        capture_provider=capture,
        stt_provider=stt,
        tts_provider=tts,
    )
    svc.push_to_talk_start()
    capture._handle_pcm_chunk(b"TXT:find python notes")
    res = await svc.push_to_talk_stop_and_transcribe()
    assert res.text == "find python notes"
    assert res.offline is True

    await svc.speak_response("Found your Python notes.")
    assert tts.spoken_items == [("windows-zira", "Found your Python notes.")]
