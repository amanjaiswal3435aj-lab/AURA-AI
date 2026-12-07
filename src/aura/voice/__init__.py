"""Phase 11 Advanced Voice Assistant package for AURA AI."""

from aura.voice.contracts import (
    AudioInputDevice,
    CaptureMode,
    TranscriptionResult,
    VoiceActivityState,
    VoiceConfig,
    VoiceSessionSnapshot,
)
from aura.voice.engine import (
    AudioCaptureProvider,
    DefaultAudioCaptureProvider,
    DefaultTextToSpeechProvider,
    FallbackSpeechToTextProvider,
    SpeechToTextProvider,
    TextToSpeechProvider,
    VoiceService,
)
from aura.voice.providers import (
    FasterWhisperSttAdapter,
    LocalTtsAdapter,
    SoundDeviceCaptureAdapter,
    is_package_available,
)

__all__ = [
    "AudioCaptureProvider",
    "AudioInputDevice",
    "CaptureMode",
    "DefaultAudioCaptureProvider",
    "DefaultTextToSpeechProvider",
    "FallbackSpeechToTextProvider",
    "FasterWhisperSttAdapter",
    "LocalTtsAdapter",
    "SoundDeviceCaptureAdapter",
    "SpeechToTextProvider",
    "TextToSpeechProvider",
    "TranscriptionResult",
    "VoiceActivityState",
    "VoiceConfig",
    "VoiceService",
    "VoiceSessionSnapshot",
    "is_package_available",
]
