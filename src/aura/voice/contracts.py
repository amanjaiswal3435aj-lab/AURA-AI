"""Contracts, configuration, and state models for Phase 11 Voice Assistant."""

from dataclasses import dataclass, field
from enum import StrEnum


class CaptureMode(StrEnum):
    """Supported voice capture modes; push-to-talk is the safe default."""

    PUSH_TO_TALK = "push_to_talk"
    VAD = "vad"
    WAKE_WORD = "wake_word"


class VoiceActivityState(StrEnum):
    """Observable microphone and spoken response states."""

    IDLE = "idle"
    RECORDING = "recording"
    TRANSCRIBING = "transcribing"
    SPEAKING = "speaking"
    INTERRUPTED = "interrupted"


@dataclass(frozen=True, slots=True)
class AudioInputDevice:
    """Metadata describing an available microphone input device."""

    device_id: str
    name: str
    is_default: bool = False
    max_input_channels: int = 1
    default_sample_rate: float = 16000.0


@dataclass(frozen=True, slots=True)
class VoiceConfig:
    """Configuration for capture, STT, VAD, optional wake-word, and TTS playback."""

    capture_mode: CaptureMode = CaptureMode.PUSH_TO_TALK
    selected_microphone_id: str | None = None
    stt_model: str = "base"
    prefer_offline_stt: bool = True
    tts_voice: str = "default"
    tts_rate: int = 175
    tts_volume: float = 1.0
    auto_speak_responses: bool = True
    vad_enabled: bool = False
    wake_word_enabled: bool = False
    wake_word: str = "hey aura"
    sample_rate: int = 16000
    channels: int = 1


@dataclass(frozen=True, slots=True)
class TranscriptionResult:
    """Speech-to-text output with metadata and offline/online provenance."""

    text: str
    language: str = "en"
    offline: bool = True
    confidence: float | None = None
    is_final: bool = True


@dataclass(frozen=True, slots=True)
class VoiceSessionSnapshot:
    """Immutable UI/service snapshot of current voice assistant posture."""

    state: VoiceActivityState = VoiceActivityState.IDLE
    capture_mode: CaptureMode = CaptureMode.PUSH_TO_TALK
    selected_microphone_id: str | None = None
    available_microphones: tuple[AudioInputDevice, ...] = ()
    tts_voice: str = "default"
    available_voices: tuple[str, ...] = ("default",)
    wake_word_enabled: bool = False
    wake_word: str = "hey aura"
    vad_enabled: bool = False
    auto_speak_responses: bool = True
    offline_stt_available: bool = False
    last_transcript: str = ""
    last_error: str | None = None
    buffered_audio_bytes: int = 0
    extra_flags: dict[str, bool] = field(default_factory=dict)
