from __future__ import annotations

import logging
import os
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from aura.voice.sanitizer import clean_text_for_tts

logger = logging.getLogger(__name__)

VoiceMode = Literal["auto", "offline", "online"]

VALID_VOICE_MODES: tuple[VoiceMode, ...] = ("auto", "offline", "online")


def resolve_voice_mode(raw: str | None = None) -> VoiceMode:
    """Resolve AURA_VOICE_MODE ('auto', 'offline', 'online'), defaulting safely to 'auto'."""
    value = (os.environ.get("AURA_VOICE_MODE", "") if raw is None else raw).strip().lower()
    if not value:
        return "auto"
    if value == "offline":
        return "offline"
    if value == "online":
        return "online"
    if value == "auto":
        return "auto"
    logger.warning(
        "Invalid AURA_VOICE_MODE=%r; expected one of %s. Falling back to 'auto'.",
        value,
        ", ".join(VALID_VOICE_MODES),
    )
    return "auto"


def default_connectivity_probe(
    host: str = "1.1.1.1",
    port: int = 443,
    timeout_s: float = 1.5,
) -> bool:
    """Lightweight TCP reachability check without sending user data."""
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


@dataclass
class VoiceRouteDecision:
    backend: Literal["offline", "online"]
    reason: str
    sanitized_text: str


class HybridVoiceRouter:
    """Routes TTS requests between offline local and online cloud providers."""

    def __init__(
        self,
        *,
        offline_speak: Callable[[str], bool],
        online_speak: Callable[[str], bool] | None = None,
        mode: VoiceMode = "auto",
        connectivity_probe: Callable[[], bool] = default_connectivity_probe,
        probe_interval_s: float = 12.0,
        debounce_failures: int = 2,
    ) -> None:
        self._offline_speak = offline_speak
        self._online_speak = online_speak
        self._mode: VoiceMode = mode
        self._probe = connectivity_probe
        self._probe_interval_s = probe_interval_s
        self._debounce_failures = max(1, debounce_failures)

        self._last_probe_ts: float = 0.0
        self._cached_online: bool = False
        self._consecutive_failures: int = 0

    @property
    def mode(self) -> VoiceMode:
        return self._mode

    def set_mode(self, mode: VoiceMode) -> None:
        self._mode = mode

    def is_online(self, *, force_refresh: bool = False) -> bool:
        now = time.monotonic()
        if not force_refresh and (now - self._last_probe_ts) < self._probe_interval_s:
            return self._cached_online

        self._last_probe_ts = now
        if self._probe():
            self._consecutive_failures = 0
            self._cached_online = True
        else:
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._debounce_failures:
                self._cached_online = False
        return self._cached_online

    def decide(self, text: str, *, is_private: bool = False) -> VoiceRouteDecision:
        sanitized = clean_text_for_tts(text)

        if is_private:
            return VoiceRouteDecision("offline", "privacy_gate", sanitized)
        if self._mode == "offline" or self._online_speak is None:
            return VoiceRouteDecision("offline", "forced_or_no_online_provider", sanitized)
        if self._mode == "online":
            return VoiceRouteDecision("online", "user_override_online", sanitized)
        if self.is_online():
            return VoiceRouteDecision("online", "auto_online_available", sanitized)
        return VoiceRouteDecision("offline", "auto_offline_no_connectivity", sanitized)

    def speak(self, text: str, *, is_private: bool = False) -> VoiceRouteDecision:
        decision = self.decide(text, is_private=is_private)
        if not decision.sanitized_text:
            return decision

        if decision.backend == "online" and self._online_speak is not None:
            try:
                ok = self._online_speak(decision.sanitized_text)
                if ok:
                    return decision
                logger.warning("Online TTS returned False; falling back to offline TTS.")
            except Exception as exc:
                logger.warning("Online TTS failed (%s); falling back to offline TTS.", exc)

            self._cached_online = False
            self._offline_speak(decision.sanitized_text)
            return VoiceRouteDecision("offline", "online_failed_fallback", decision.sanitized_text)

        self._offline_speak(decision.sanitized_text)
        return decision
