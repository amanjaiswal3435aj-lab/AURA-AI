"""Phase 11 Advanced Voice Assistant package for AURA AI."""

from aura.voice.contracts import (
    AudioInputDevice,
    CaptureMode,
    TranscriptionResult,
    VoiceActivityState,
    VoiceConfig,
    VoiceSessionSnapshot,
)
from aura.voice.edge_tts_provider import (
    DEFAULT_EDGE_VOICES,
    EdgeTtsOnlineProvider,
    select_edge_voice,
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
from aura.voice.hybrid_tts import HybridTtsProvider
from aura.voice.providers import (
    FasterWhisperSttAdapter,
    LocalTtsAdapter,
    SoundDeviceCaptureAdapter,
    is_package_available,
)
from aura.voice.router import (
    VALID_VOICE_MODES,
    HybridVoiceRouter,
    VoiceMode,
    VoiceRouteDecision,
    default_connectivity_probe,
    resolve_voice_mode,
)
from aura.voice.sanitizer import (
    AURA_MULTILINGUAL_VOICE_PROMPT,
    clean_text_for_tts,
)
from aura.voice.supertonic_tts_provider import (
    DEFAULT_SUPERTONIC_VOICES,
    SupertonicOfflineTtsProvider,
    select_supertonic_lang,
    select_supertonic_voice,
)
from aura.voice.vad import (
    VadDecision,
    VoiceActivityDetector,
    WakeWordDetector,
    WakeWordMatch,
)

__all__ = [
    "AURA_MULTILINGUAL_VOICE_PROMPT",
    "AudioCaptureProvider",
    "AudioInputDevice",
    "CaptureMode",
    "DEFAULT_EDGE_VOICES",
    "DEFAULT_SUPERTONIC_VOICES",
    "DefaultAudioCaptureProvider",
    "DefaultTextToSpeechProvider",
    "EdgeTtsOnlineProvider",
    "FallbackSpeechToTextProvider",
    "FasterWhisperSttAdapter",
    "HybridTtsProvider",
    "HybridVoiceRouter",
    "LocalTtsAdapter",
    "SoundDeviceCaptureAdapter",
    "SpeechToTextProvider",
    "SupertonicOfflineTtsProvider",
    "TextToSpeechProvider",
    "TranscriptionResult",
    "VadDecision",
    "VoiceActivityDetector",
    "VoiceActivityState",
    "VoiceConfig",
    "VoiceMode",
    "VALID_VOICE_MODES",
    "VoiceRouteDecision",
    "VoiceService",
    "VoiceSessionSnapshot",
    "WakeWordDetector",
    "WakeWordMatch",
    "clean_text_for_tts",
    "default_connectivity_probe",
    "is_package_available",
    "select_edge_voice",
    "select_supertonic_lang",
    "resolve_voice_mode",
    "select_supertonic_voice",
]
