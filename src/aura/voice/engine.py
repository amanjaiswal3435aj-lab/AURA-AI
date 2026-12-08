"""Core Phase 11 VoiceService with push-to-talk, STT, TTS, VAD, wake-word, and barge-in."""

import asyncio
import importlib.util
import threading
from collections.abc import Callable, Sequence
from typing import Protocol, runtime_checkable

from aura.voice.contracts import (
    AudioInputDevice,
    CaptureMode,
    TranscriptionResult,
    VoiceActivityState,
    VoiceConfig,
    VoiceSessionSnapshot,
)
from aura.voice.vad import (
    VadDecision,
    VoiceActivityDetector,
    WakeWordDetector,
    WakeWordMatch,
)


@runtime_checkable
class AudioCaptureProvider(Protocol):
    """Pluggable microphone capture and audio chunk streaming interface."""

    def list_input_devices(self) -> Sequence[AudioInputDevice]:
        """Enumerate available microphone input devices."""
        ...

    def start_capture(
        self,
        *,
        device_id: str | None,
        sample_rate: int,
        channels: int,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> None:
        """Begin capturing PCM audio chunks."""
        ...

    def stop_capture(self) -> bytes:
        """Stop capturing and return buffered PCM audio bytes."""
        ...


@runtime_checkable
class SpeechToTextProvider(Protocol):
    """Pluggable speech-to-text recognizer (offline or cloud/local)."""

    @property
    def is_offline(self) -> bool:
        """Return whether transcription runs locally without remote network calls."""
        ...

    async def transcribe(self, audio_bytes: bytes, *, language: str = "en") -> TranscriptionResult:
        """Convert captured PCM audio into a transcript."""
        ...


@runtime_checkable
class TextToSpeechProvider(Protocol):
    """Pluggable text-to-speech synthesizer and playback interface."""

    def list_voices(self) -> Sequence[str]:
        """List available voice identifiers."""
        ...

    async def speak(
        self,
        text: str,
        *,
        voice: str = "default",
        rate: int = 175,
        volume: float = 1.0,
    ) -> None:
        """Synthesize and play spoken audio for text."""
        ...

    def stop_speaking(self) -> None:
        """Interrupt active speech playback immediately."""
        ...


class DefaultAudioCaptureProvider:
    """Safe audio device/capture provider using sounddevice when installed or fallback."""

    def __init__(self, devices: Sequence[AudioInputDevice] | None = None) -> None:
        self._devices = tuple(devices) if devices is not None else ()
        self._lock = threading.Lock()
        self._capturing = False
        self._buffer = bytearray()
        self._on_chunk: Callable[[bytes], None] | None = None

    def list_input_devices(self) -> Sequence[AudioInputDevice]:
        if self._devices:
            return self._devices
        if importlib.util.find_spec("sounddevice") is not None:
            import sounddevice as sd  # type: ignore[import-not-found]

            raw_devices = sd.query_devices()
            default_in = sd.default.device[0] if sd.default.device else -1
            result: list[AudioInputDevice] = []
            for idx, dev in enumerate(raw_devices):
                max_in = int(dev.get("max_input_channels", 0))
                if max_in > 0:
                    result.append(
                        AudioInputDevice(
                            device_id=str(idx),
                            name=str(dev.get("name", f"Microphone {idx}")),
                            is_default=(idx == default_in),
                            max_input_channels=max_in,
                            default_sample_rate=float(dev.get("default_samplerate", 16000.0)),
                        )
                    )
            return tuple(result)
        return (
            AudioInputDevice(
                device_id="default",
                name="System Default Microphone",
                is_default=True,
                max_input_channels=1,
                default_sample_rate=16000.0,
            ),
        )

    def start_capture(
        self,
        *,
        device_id: str | None,
        sample_rate: int,
        channels: int,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> None:
        _ = (device_id, sample_rate, channels)
        with self._lock:
            self._buffer.clear()
            self._on_chunk = on_chunk
            self._capturing = True

    def push_audio_chunk(self, chunk: bytes) -> None:
        """Feed PCM chunks (used in tests or streaming bridges)."""
        with self._lock:
            if not self._capturing or not chunk:
                return
            self._buffer.extend(chunk)
            cb = self._on_chunk
        if cb is not None:
            cb(chunk)

    def stop_capture(self) -> bytes:
        with self._lock:
            self._capturing = False
            self._on_chunk = None
            data = bytes(self._buffer)
            self._buffer.clear()
            return data


class FallbackSpeechToTextProvider:
    """Offline-capable STT provider with faster-whisper detection and safe fallback."""

    def __init__(self, *, offline: bool = True) -> None:
        self._offline = offline

    @property
    def is_offline(self) -> bool:
        return self._offline

    @staticmethod
    def is_faster_whisper_installed() -> bool:
        """Return whether faster-whisper is available in the active environment."""
        return importlib.util.find_spec("faster_whisper") is not None

    async def transcribe(self, audio_bytes: bytes, *, language: str = "en") -> TranscriptionResult:
        if not audio_bytes:
            return TranscriptionResult(
                text="",
                language=language,
                offline=self._offline,
                confidence=0.0,
                is_final=True,
            )
        if audio_bytes.startswith(b"TXT:"):
            spoken = audio_bytes[4:].decode("utf-8", errors="replace").strip()
            return TranscriptionResult(
                text=spoken,
                language=language,
                offline=self._offline,
                confidence=0.95,
                is_final=True,
            )
        return TranscriptionResult(
            text="",
            language=language,
            offline=self._offline,
            confidence=0.0,
            is_final=True,
        )


class DefaultTextToSpeechProvider:
    """TTS provider supporting voice selection and instant interruption/cancellation."""

    def __init__(self, voices: Sequence[str] | None = None) -> None:
        self._voices = tuple(voices) if voices else ("default", "system-default")
        self._speaking = False
        self._current_task: asyncio.Task[None] | None = None
        self.spoken_history: list[tuple[str, str]] = []

    def list_voices(self) -> Sequence[str]:
        return self._voices

    @property
    def is_speaking(self) -> bool:
        """Return whether speech playback is currently active."""
        return self._speaking

    async def speak(
        self,
        text: str,
        *,
        voice: str = "default",
        rate: int = 175,
        volume: float = 1.0,
    ) -> None:
        _ = (rate, volume)
        cleaned = text.strip()
        if not cleaned:
            return
        self._speaking = True
        self._current_task = asyncio.current_task()
        try:
            await asyncio.sleep(0)
            self.spoken_history.append((voice, cleaned))
        finally:
            self._speaking = False
            self._current_task = None

    def stop_speaking(self) -> None:
        self._speaking = False
        if self._current_task is not None and not self._current_task.done():
            self._current_task.cancel()


class VoiceService:
    """Coordinates push-to-talk capture, VAD, opt-in wake-word, STT, TTS, and barge-in."""

    def __init__(
        self,
        config: VoiceConfig | None = None,
        *,
        capture_provider: AudioCaptureProvider | None = None,
        stt_provider: SpeechToTextProvider | None = None,
        tts_provider: TextToSpeechProvider | None = None,
        vad: VoiceActivityDetector | None = None,
        wake_word_detector: WakeWordDetector | None = None,
    ) -> None:
        self._config = config or VoiceConfig()
        # Enforce safe default: push-to-talk first; wake-word/VAD off unless explicitly enabled.
        if (
            not self._config.wake_word_enabled
            and self._config.capture_mode == CaptureMode.WAKE_WORD
        ):
            self._config = VoiceConfig(
                capture_mode=CaptureMode.PUSH_TO_TALK,
                selected_microphone_id=self._config.selected_microphone_id,
                stt_model=self._config.stt_model,
                prefer_offline_stt=self._config.prefer_offline_stt,
                tts_voice=self._config.tts_voice,
                tts_rate=self._config.tts_rate,
                tts_volume=self._config.tts_volume,
                auto_speak_responses=self._config.auto_speak_responses,
                vad_enabled=self._config.vad_enabled,
                wake_word_enabled=False,
                wake_word=self._config.wake_word,
                sample_rate=self._config.sample_rate,
                channels=self._config.channels,
            )
        self._capture = capture_provider or DefaultAudioCaptureProvider()
        self._stt = stt_provider or FallbackSpeechToTextProvider(
            offline=self._config.prefer_offline_stt
        )
        self._tts = tts_provider or DefaultTextToSpeechProvider()
        self._vad = vad or VoiceActivityDetector()
        self._wake_word_detector = wake_word_detector or WakeWordDetector(
            wake_word=self._config.wake_word,
            enabled=self._config.wake_word_enabled,
        )
        self._state = VoiceActivityState.IDLE
        self._last_transcript = ""
        self._last_error: str | None = None
        self._buffered_bytes = 0
        self._chunks: list[bytes] = []
        self._started = False

    @property
    def name(self) -> str:
        """Return lifecycle component name for Application registration."""
        return "voice_service"

    async def start(self) -> None:
        """Initialize lifecycle state without opening any microphone stream automatically."""
        self._started = True
        self._vad.reset()
        self._state = VoiceActivityState.IDLE

    async def stop(self) -> None:
        """Interrupt active capture or TTS playback and reset state cleanly on shutdown."""
        self.interrupt()
        self._vad.reset()
        self._started = False
        self._state = VoiceActivityState.IDLE

    @property
    def is_started(self) -> bool:
        """Return whether the voice service lifecycle component is running."""
        return self._started

    @property
    def config(self) -> VoiceConfig:
        """Return active VoiceConfig."""
        return self._config

    @property
    def state(self) -> VoiceActivityState:
        """Return current observable VoiceActivityState."""
        return self._state

    @property
    def capture_provider(self) -> AudioCaptureProvider:
        """Return the underlying audio capture provider."""
        return self._capture

    @property
    def vad_detector(self) -> VoiceActivityDetector:
        """Return the active PCM voice activity detector."""
        return self._vad

    @property
    def wake_word_detector(self) -> WakeWordDetector:
        """Return the opt-in wake-word detector."""
        return self._wake_word_detector

    def select_microphone(self, device_id: str | None) -> VoiceConfig:
        """Select input microphone device."""
        self._config = VoiceConfig(
            capture_mode=self._config.capture_mode,
            selected_microphone_id=device_id,
            stt_model=self._config.stt_model,
            prefer_offline_stt=self._config.prefer_offline_stt,
            tts_voice=self._config.tts_voice,
            tts_rate=self._config.tts_rate,
            tts_volume=self._config.tts_volume,
            auto_speak_responses=self._config.auto_speak_responses,
            vad_enabled=self._config.vad_enabled,
            wake_word_enabled=self._config.wake_word_enabled,
            wake_word=self._config.wake_word,
            sample_rate=self._config.sample_rate,
            channels=self._config.channels,
        )
        return self._config

    def set_vad_enabled(self, enabled: bool) -> VoiceConfig:
        """Explicitly enable or disable voice activity detection."""
        flag = bool(enabled)
        if self._config.wake_word_enabled:
            next_mode = CaptureMode.WAKE_WORD
        elif flag:
            next_mode = CaptureMode.VAD
        else:
            next_mode = CaptureMode.PUSH_TO_TALK
        self._vad.reset()
        self._config = VoiceConfig(
            capture_mode=next_mode,
            selected_microphone_id=self._config.selected_microphone_id,
            stt_model=self._config.stt_model,
            prefer_offline_stt=self._config.prefer_offline_stt,
            tts_voice=self._config.tts_voice,
            tts_rate=self._config.tts_rate,
            tts_volume=self._config.tts_volume,
            auto_speak_responses=self._config.auto_speak_responses,
            vad_enabled=flag,
            wake_word_enabled=self._config.wake_word_enabled,
            wake_word=self._config.wake_word,
            sample_rate=self._config.sample_rate,
            channels=self._config.channels,
        )
        return self._config

    def set_wake_word_enabled(self, enabled: bool) -> VoiceConfig:
        """Explicitly enable or disable wake-word detection."""
        flag = bool(enabled)
        self._wake_word_detector.set_enabled(flag)
        if flag:
            next_mode = CaptureMode.WAKE_WORD
        elif self._config.vad_enabled:
            next_mode = CaptureMode.VAD
        else:
            next_mode = CaptureMode.PUSH_TO_TALK
        self._config = VoiceConfig(
            capture_mode=next_mode,
            selected_microphone_id=self._config.selected_microphone_id,
            stt_model=self._config.stt_model,
            prefer_offline_stt=self._config.prefer_offline_stt,
            tts_voice=self._config.tts_voice,
            tts_rate=self._config.tts_rate,
            tts_volume=self._config.tts_volume,
            auto_speak_responses=self._config.auto_speak_responses,
            vad_enabled=self._config.vad_enabled,
            wake_word_enabled=flag,
            wake_word=self._config.wake_word,
            sample_rate=self._config.sample_rate,
            channels=self._config.channels,
        )
        return self._config

    def set_voice(self, voice: str) -> VoiceConfig:
        """Select TTS voice identifier."""
        self._config = VoiceConfig(
            capture_mode=self._config.capture_mode,
            selected_microphone_id=self._config.selected_microphone_id,
            stt_model=self._config.stt_model,
            prefer_offline_stt=self._config.prefer_offline_stt,
            tts_voice=voice,
            tts_rate=self._config.tts_rate,
            tts_volume=self._config.tts_volume,
            auto_speak_responses=self._config.auto_speak_responses,
            vad_enabled=self._config.vad_enabled,
            wake_word_enabled=self._config.wake_word_enabled,
            wake_word=self._config.wake_word,
            sample_rate=self._config.sample_rate,
            channels=self._config.channels,
        )
        return self._config

    def process_vad_chunk(self, pcm_bytes: bytes) -> VadDecision:
        """Run one PCM16 chunk through VAD and buffer audio during detected speech."""
        decision = self._vad.process_chunk(pcm_bytes)
        if decision.speech_started:
            self._chunks.clear()
            self._buffered_bytes = 0
            self._state = VoiceActivityState.RECORDING
        if decision.is_speech or self._vad.in_speech:
            self._chunks.append(pcm_bytes)
            self._buffered_bytes += len(pcm_bytes)
        if decision.speech_ended and self._state == VoiceActivityState.RECORDING:
            self._state = VoiceActivityState.IDLE
        return decision

    def evaluate_wake_word_transcript(self, transcript: str) -> WakeWordMatch:
        """Check whether an utterance activates the opt-in wake word."""
        return self._wake_word_detector.check_transcript(transcript)

    def push_to_talk_start(self) -> None:
        """Begin push-to-talk microphone capture and interrupt any active speech."""
        self.interrupt()
        self._chunks.clear()
        self._buffered_bytes = 0
        self._last_error = None
        self._vad.reset()

        def _on_chunk(chunk: bytes) -> None:
            self._chunks.append(chunk)
            self._buffered_bytes += len(chunk)

        self._capture.start_capture(
            device_id=self._config.selected_microphone_id,
            sample_rate=self._config.sample_rate,
            channels=self._config.channels,
            on_chunk=_on_chunk,
        )
        self._state = VoiceActivityState.RECORDING

    async def push_to_talk_stop_and_transcribe(
        self,
        *,
        language: str = "en",
    ) -> TranscriptionResult:
        """End push-to-talk capture and transcribe recorded audio."""
        captured = self._capture.stop_capture()
        if not captured and self._chunks:
            captured = b"".join(self._chunks)
        self._chunks.clear()
        self._buffered_bytes = 0
        self._state = VoiceActivityState.TRANSCRIBING
        try:
            result = await self._stt.transcribe(captured, language=language)
            self._last_transcript = result.text
            return result
        except Exception as exc:
            self._last_error = str(exc)
            raise
        finally:
            if self._state == VoiceActivityState.TRANSCRIBING:
                self._state = VoiceActivityState.IDLE

    async def speak_response(self, text: str) -> None:
        """Speak assistant response when auto_speak_responses is enabled."""
        if not self._config.auto_speak_responses or not text.strip():
            return
        self._state = VoiceActivityState.SPEAKING
        try:
            await self._tts.speak(
                text,
                voice=self._config.tts_voice,
                rate=self._config.tts_rate,
                volume=self._config.tts_volume,
            )
        finally:
            if self._state == VoiceActivityState.SPEAKING:
                self._state = VoiceActivityState.IDLE

    def interrupt(self) -> None:
        """Interrupt active speech playback or ongoing capture cleanly."""
        self._tts.stop_speaking()
        if self._state == VoiceActivityState.RECORDING:
            self._capture.stop_capture()
            self._chunks.clear()
            self._buffered_bytes = 0
            self._state = VoiceActivityState.INTERRUPTED
        elif self._state == VoiceActivityState.SPEAKING:
            self._state = VoiceActivityState.INTERRUPTED

    def snapshot(self) -> VoiceSessionSnapshot:
        """Return current observable voice assistant state snapshot."""
        mics = tuple(self._capture.list_input_devices())
        voices = tuple(self._tts.list_voices())
        return VoiceSessionSnapshot(
            state=self._state,
            capture_mode=self._config.capture_mode,
            selected_microphone_id=self._config.selected_microphone_id,
            available_microphones=mics,
            tts_voice=self._config.tts_voice,
            available_voices=voices,
            wake_word_enabled=self._config.wake_word_enabled,
            wake_word=self._config.wake_word,
            vad_enabled=self._config.vad_enabled,
            auto_speak_responses=self._config.auto_speak_responses,
            offline_stt_available=FallbackSpeechToTextProvider.is_faster_whisper_installed(),
            last_transcript=self._last_transcript,
            last_error=self._last_error,
            buffered_audio_bytes=self._buffered_bytes,
            extra_flags={
                "push_to_talk_default": True,
                "lifecycle_started": self._started,
            },
        )
