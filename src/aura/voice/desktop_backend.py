"""Live voice and TTS backend bridge for AURA AI desktop controls."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from aura.multimodal.voice_vision import FullDuplexVoiceController, VoiceTurnState
from aura.voice.edge_tts_provider import DEFAULT_EDGE_VOICE, EdgeTtsOnlineProvider
from aura.voice.hybrid_tts import HybridTtsProvider
from aura.voice.providers import LocalTtsAdapter
from aura.voice.router import VALID_VOICE_MODES, VoiceMode, resolve_voice_mode
from aura.voice.streaming_tts import QueuedTtsStreamer, SentenceStreamChunker
from aura.voice.supertonic_tts_provider import (
    DEFAULT_SUPERTONIC_VOICES,
    SupertonicOfflineTtsProvider,
)

logger = logging.getLogger("aura.voice.desktop_backend")

__all__ = [
    "VALID_VOICE_MODES",
    "DesktopVoiceBackend",
    "build_hybrid_tts_provider",
    "resolve_voice_mode",
]


def build_hybrid_tts_provider(
    *,
    offline_provider: Any,
    online_provider: Any,
    voice_mode: str | None = None,
) -> tuple[HybridTtsProvider, VoiceMode]:
    """Construct HybridTtsProvider with native VoiceMode while keeping privacy gating."""
    mode = resolve_voice_mode(voice_mode)
    return (
        HybridTtsProvider(
            offline_provider=offline_provider,
            online_provider=online_provider,
            mode=mode,
        ),
        mode,
    )


class DesktopVoiceBackend:
    """Thread-safe voice backend connecting capture/STT, streaming Hybrid TTS, and barge-in."""

    def __init__(
        self,
        voice_service: Any | None = None,
        on_transcript: Callable[[str], None] | None = None,
        default_voice: str = "default",
        tts_provider: Any | None = None,
        voice_mode: str | None = None,
    ) -> None:
        self._voice_service = voice_service
        self._on_transcript = on_transcript
        if default_voice and default_voice != "default":
            self._voice = default_voice
        else:
            self._voice = os.environ.get("AURA_EDGE_VOICE", "").strip() or DEFAULT_EDGE_VOICE
        if tts_provider is not None:
            self._tts_provider = tts_provider
            if voice_mode is not None:
                self._voice_mode: VoiceMode = resolve_voice_mode(voice_mode)
            else:
                provider_mode = getattr(tts_provider, "mode", None)
                if provider_mode is None:
                    router = getattr(tts_provider, "_router", None)
                    provider_mode = getattr(router, "mode", None)
                self._voice_mode = (
                    resolve_voice_mode(provider_mode)
                    if isinstance(provider_mode, str)
                    else "auto"
                )
        else:
            self._tts_provider, self._voice_mode = build_hybrid_tts_provider(
                offline_provider=SupertonicOfflineTtsProvider(
                    fallback_provider=LocalTtsAdapter(),
                ),
                online_provider=EdgeTtsOnlineProvider(),
                voice_mode=voice_mode,
            )
        self._microphone_id: str | None = None
        self._listening = False
        self._lock = threading.Lock()
        self._active_proc: subprocess.Popen[bytes] | None = None
        self._activity_callback: Callable[[str], None] | None = None
        self._chunker = SentenceStreamChunker()
        self._streamer = QueuedTtsStreamer(
            self._speak_sync_job,
            self._stop_tts_provider,
            on_state_change=self._handle_streamer_state,
        )
        self._barge_in = FullDuplexVoiceController(on_stop_tts=self.interrupt_speech)
        self._stream_active = False
        self._stop_event = threading.Event()
        self._speech_thread: threading.Thread | None = None

    @property
    def voice_mode(self) -> VoiceMode:
        return self._voice_mode

    @property
    def last_decision(self) -> Any | None:
        return getattr(self._tts_provider, "last_decision", None)

    @property
    def is_speaking(self) -> bool:
        """Return whether streaming or queued TTS playback is currently active."""
        return self._streamer.is_speaking

    def set_activity_callback(self, callback: Callable[[str], None] | None) -> None:
        """Register an optional listener for voice state ('listening','speaking','idle')."""
        with self._lock:
            self._activity_callback = callback

    def set_cadence_callback(self, callback: Callable[[float], None] | None) -> None:
        """Register an optional listener for TTS speaking cadence pulses (0.0-1.0)."""
        self._streamer.set_cadence_callback(callback)

    def _emit_activity(self, state: str) -> None:
        with self._lock:
            cb = self._activity_callback
        if cb is not None:
            try:
                cb(state)
            except Exception as exc:
                logger.debug("Voice activity callback skipped: %s", exc)

    def _handle_streamer_state(self, state: str) -> None:
        if state == "speaking":
            self._barge_in.state = VoiceTurnState.SPEAKING
        elif state in {"idle", "interrupted"}:
            self._barge_in.state = VoiceTurnState.IDLE
        self._emit_activity(state)

    def _resolve_effective_voice(self, *, is_private: bool) -> str:
        with self._lock:
            voice = self._voice
        if voice in DEFAULT_SUPERTONIC_VOICES and not is_private and self._voice_mode != "offline":
            return os.environ.get("AURA_EDGE_VOICE", "").strip() or DEFAULT_EDGE_VOICE
        return voice

    def _stop_tts_provider(self) -> None:
        try:
            self._tts_provider.stop_speaking()
        except Exception as exc:
            logger.debug("Hybrid TTS stop_speaking skipped: %s", exc)
        with self._lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError as exc:
                logger.debug("Speech process terminate skipped: %s", exc)

    def set_microphone(self, device_id: str) -> None:
        with self._lock:
            self._microphone_id = device_id or None
            svc = self._voice_service
        if svc is not None and hasattr(svc, "set_microphone"):
            svc.set_microphone(self._microphone_id)
        elif svc is not None and hasattr(svc, "select_microphone"):
            svc.select_microphone(self._microphone_id)

    def set_voice(self, voice_name: str) -> None:
        with self._lock:
            if voice_name:
                self._voice = voice_name
                svc = self._voice_service
            else:
                svc = None
        if svc is not None and hasattr(svc, "set_voice"):
            svc.set_voice(voice_name)

    def start_listening(self) -> None:
        """Start microphone capture / push-to-talk via attached VoiceService if present."""
        self.interrupt_speech()
        with self._lock:
            self._listening = True
            svc = self._voice_service
        if svc is not None:
            if hasattr(svc, "start_listening"):
                svc.start_listening()
            elif hasattr(svc, "push_to_talk_start"):
                svc.push_to_talk_start()
        self._barge_in.begin_listening()
        self._emit_activity("listening")
        logger.debug("Voice capture started (mic=%s)", self._microphone_id or "default")

    def stop_listening(self) -> None:
        """Stop microphone capture and deliver any transcript to the callback."""
        with self._lock:
            self._listening = False
            svc = self._voice_service
        if svc is not None and hasattr(svc, "stop_listening"):
            result = svc.stop_listening()
            transcript = result.strip() if isinstance(result, str) else ""
            if transcript and callable(self._on_transcript):
                self._on_transcript(transcript)
            self._emit_activity("idle")
        elif svc is not None and hasattr(svc, "push_to_talk_stop_and_transcribe"):
            threading.Thread(
                target=self._run_voice_service_transcribe,
                args=(svc,),
                name="aura-stt-worker",
                daemon=True,
            ).start()
        else:
            self._emit_activity("idle")
        logger.debug("Voice capture stopped")

    def _run_voice_service_transcribe(self, svc: Any) -> None:
        try:
            result = asyncio.run(svc.push_to_talk_stop_and_transcribe())
            transcript = str(getattr(result, "text", "") or "").strip()
            if transcript and callable(self._on_transcript):
                self._on_transcript(transcript)
        except Exception as exc:
            logger.warning("Push-to-talk transcription failed: %s", exc)
        finally:
            self._emit_activity("idle")

    def set_speaking_state_for_barge_in(self, speaking: bool) -> None:
        """Explicitly mark speaking state for live RMS barge-in checks."""
        self._barge_in.state = VoiceTurnState.SPEAKING if speaking else VoiceTurnState.IDLE

    def observe_audio_energy(self, rms_energy: float, *, vad_active: bool = True) -> bool:
        """Feed a live mic RMS level; returns True when barge-in interrupted active speech."""
        return self._barge_in.observe_audio_frame(rms_energy, vad_active=vad_active)

    def interrupt_speech(self) -> None:
        """Cancel active TTS synthesis/playback and drop queued utterances immediately."""
        with self._lock:
            self._chunker.reset()
            self._stream_active = False
        self._stop_event.set()
        self._streamer.interrupt()
        self._barge_in.state = VoiceTurnState.IDLE
        logger.debug("Speech playback interrupted")

    def begin_speech_stream(self) -> None:
        """Prepare the sentence chunker and FIFO queue for a new streaming assistant reply."""
        self.interrupt_speech()
        with self._lock:
            self._chunker.reset()
            self._stream_active = True

    def push_speech_delta(self, delta: str, *, is_private: bool = False) -> int:
        """Feed one streamed text delta and enqueue any completed sentences immediately."""
        if not delta:
            return 0
        with self._lock:
            if not self._stream_active:
                self._chunker.reset()
                self._stream_active = True
            sentences = self._chunker.push(delta)
        voice = self._resolve_effective_voice(is_private=is_private)
        for sentence in sentences:
            self._streamer.enqueue(sentence, voice=voice, is_private=is_private)
        return len(sentences)

    def finish_speech_stream(self, *, is_private: bool = False) -> int:
        """Flush trailing buffered text into the FIFO speech queue at end-of-stream."""
        with self._lock:
            sentences = self._chunker.flush()
            self._stream_active = False
        voice = self._resolve_effective_voice(is_private=is_private)
        for sentence in sentences:
            self._streamer.enqueue(sentence, voice=voice, is_private=is_private)
        return len(sentences)

    def speak_acknowledgment(self, text: str, *, is_private: bool = False) -> None:
        """Play a short latency-masking micro-cue without blocking the Qt UI thread."""
        cleaned = text.strip()
        if not cleaned:
            return
        voice = self._resolve_effective_voice(is_private=is_private)
        self._stop_event.clear()
        self._streamer.replace(cleaned, voice=voice, is_private=is_private)
        self._speech_thread = getattr(self._streamer, '_worker', None)

    def speak(self, text: str, *, is_private: bool = False) -> None:
        """Synthesize and play assistant text in a background worker without blocking Qt UI."""
        cleaned = text.strip()
        if not cleaned:
            return
        voice = self._resolve_effective_voice(is_private=is_private)
        with self._lock:
            self._chunker.reset()
            self._stream_active = False
        self._stop_event.clear()
        self._streamer.replace(cleaned, voice=voice, is_private=is_private)
        self._speech_thread = getattr(self._streamer, '_worker', None)

    def shutdown_stream(self) -> None:
        """Interrupt speech and stop the background TTS queue worker cleanly."""
        self._streamer.shutdown()

    def _speak_sync_job(self, text: str, voice: str, is_private: bool) -> None:
        asyncio.run(self._invoke_tts(text, voice=voice, is_private=is_private))

    async def _invoke_tts(self, text: str, *, voice: str, is_private: bool) -> None:
        try:
            await self._tts_provider.speak(text, voice=voice, is_private=is_private)
        except TypeError:
            await self._tts_provider.speak(text, voice=voice)
