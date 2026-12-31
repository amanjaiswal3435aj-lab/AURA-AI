from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from aura.voice.router import (
    HybridVoiceRouter,
    VoiceMode,
    VoiceRouteDecision,
    default_connectivity_probe,
)

logger = logging.getLogger(__name__)


class HybridTtsProvider:
    """Async TextToSpeechProvider wrapper using HybridVoiceRouter."""

    def __init__(
        self,
        *,
        offline_provider: Any,
        online_provider: Any | None = None,
        mode: VoiceMode = "auto",
        connectivity_probe: Callable[[], bool] = default_connectivity_probe,
        probe_interval_s: float = 12.0,
        debounce_failures: int = 2,
    ) -> None:
        self._offline = offline_provider
        self._online = online_provider
        self._router = HybridVoiceRouter(
            offline_speak=lambda _text: True,
            online_speak=(lambda _text: True) if online_provider is not None else None,
            mode=mode,
            connectivity_probe=connectivity_probe,
            probe_interval_s=probe_interval_s,
            debounce_failures=debounce_failures,
        )
        self.last_decision: VoiceRouteDecision | None = None
        self._stop_requested: bool = False

    @property
    def mode(self) -> VoiceMode:
        return self._router.mode

    def set_mode(self, mode: VoiceMode) -> None:
        self._router.set_mode(mode)

    def list_voices(self) -> Sequence[str]:
        voices: list[str] = []
        for provider in (self._offline, self._online):
            if provider is not None:
                voices.extend(provider.list_voices())
        return list(dict.fromkeys(voices))

    async def speak(
        self,
        text: str,
        *,
        voice: str = "default",
        rate: int = 175,
        volume: float = 1.0,
        is_private: bool = False,
    ) -> None:
        self._stop_requested = False
        decision = self._router.decide(text, is_private=is_private)
        self.last_decision = decision
        if not decision.sanitized_text:
            return

        if decision.backend == "online" and self._online is not None:
            try:
                await self._online.speak(
                    decision.sanitized_text,
                    voice=voice,
                    rate=rate,
                    volume=volume,
                )
                return
            except Exception as exc:
                if self._stop_requested:
                    return
                logger.warning(
                    "Online TTS failed (%s); falling back to offline TTS.", exc, exc_info=True
                )
                self.last_decision = VoiceRouteDecision(
                    "offline",
                    "online_failed_fallback",
                    decision.sanitized_text,
                )

        if self._stop_requested:
            return
        await self._offline.speak(
            decision.sanitized_text,
            voice=voice,
            rate=rate,
            volume=volume,
        )

    def stop_speaking(self) -> None:
        self._stop_requested = True
        if self._online is not None:
            try:
                self._online.stop_speaking()
            except Exception:
                logger.debug("Ignored best-effort voice cleanup error.", exc_info=True)
        self._offline.stop_speaking()
