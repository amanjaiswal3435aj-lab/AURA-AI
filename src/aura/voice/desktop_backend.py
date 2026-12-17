"""Live voice and TTS backend bridge for AURA AI desktop controls."""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from aura.voice.edge_tts_provider import DEFAULT_EDGE_VOICE, EdgeTtsOnlineProvider
from aura.voice.hybrid_tts import HybridTtsProvider
from aura.voice.providers import LocalTtsAdapter
from aura.voice.router import VALID_VOICE_MODES, VoiceMode, resolve_voice_mode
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
    """Thread-safe voice backend connecting capture/STT and Hybrid TTS to VoiceControlsWidget."""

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
        self._speech_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._active_proc: subprocess.Popen[bytes] | None = None

    @property
    def voice_mode(self) -> VoiceMode:
        return self._voice_mode

    @property
    def last_decision(self) -> Any | None:
        return getattr(self._tts_provider, "last_decision", None)

    def set_microphone(self, device_id: str) -> None:
        with self._lock:
            self._microphone_id = device_id or None
            svc = self._voice_service
        if svc is not None and hasattr(svc, "set_microphone"):
            svc.set_microphone(self._microphone_id)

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
        with self._lock:
            self._listening = True
            svc = self._voice_service
        if svc is not None and hasattr(svc, "start_listening"):
            svc.start_listening()
        logger.debug("Voice capture started (mic=%s)", self._microphone_id or "default")

    def stop_listening(self) -> None:
        """Stop microphone capture and deliver any transcript to the callback."""
        with self._lock:
            self._listening = False
            svc = self._voice_service
        transcript = ""
        if svc is not None and hasattr(svc, "stop_listening"):
            result = svc.stop_listening()
            if isinstance(result, str):
                transcript = result.strip()
        if transcript and callable(self._on_transcript):
            self._on_transcript(transcript)
        logger.debug("Voice capture stopped")

    def interrupt_speech(self) -> None:
        """Cancel active TTS synthesis/playback immediately (barge-in)."""
        self._stop_event.set()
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
        logger.debug("Speech playback interrupted")

    def speak(self, text: str, *, is_private: bool = False) -> None:
        """Synthesize and play assistant text in a background worker without blocking Qt UI."""
        cleaned = text.strip()
        if not cleaned:
            return
        self.interrupt_speech()
        self._stop_event.clear()
        thread = threading.Thread(
            target=self._synthesize_worker,
            args=(cleaned,),
            kwargs={"is_private": is_private},
            name="aura-tts-worker",
            daemon=True,
        )
        with self._lock:
            self._speech_thread = thread
        thread.start()

    def _synthesize_worker(self, text: str, *, is_private: bool = False) -> None:
        with self._lock:
            voice = self._voice
        if self._stop_event.is_set():
            return

        # Keep Edge online voice valid when a Supertonic preset is selected outside offline mode.
        if voice in DEFAULT_SUPERTONIC_VOICES and not is_private and self._voice_mode != "offline":
            effective_voice = os.environ.get("AURA_EDGE_VOICE", "").strip() or DEFAULT_EDGE_VOICE
        else:
            effective_voice = voice

        try:
            asyncio.run(self._invoke_tts(text, voice=effective_voice, is_private=is_private))
        except Exception as exc:
            if self._stop_event.is_set():
                return
            logger.warning("Hybrid TTS worker failed: %s", exc)

    async def _invoke_tts(self, text: str, *, voice: str, is_private: bool) -> None:
        try:
            await self._tts_provider.speak(text, voice=voice, is_private=is_private)
        except TypeError:
            await self._tts_provider.speak(text, voice=voice)
