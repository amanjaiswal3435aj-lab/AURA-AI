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
from aura.voice.vad import (
    VadDecision,
    VoiceActivityDetector,
    WakeWordDetector,
    WakeWordMatch,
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
    "VadDecision",
    "VoiceActivityDetector",
    "VoiceActivityState",
    "VoiceConfig",
    "VoiceService",
    "VoiceSessionSnapshot",
    "WakeWordDetector",
    "WakeWordMatch",
    "is_package_available",
]
