from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from aura.voice.providers import is_package_available

logger = logging.getLogger(__name__)

DEFAULT_SUPERTONIC_VOICE = "F1"

DEFAULT_SUPERTONIC_VOICES: tuple[str, ...] = (
    "F1",
    "F2",
    "F3",
    "F4",
    "F5",
    "M1",
    "M2",
    "M3",
    "M4",
    "M5",
)


def select_supertonic_lang(text: str) -> str:
    """Return 'hi' when Devanagari characters are present, otherwise 'en'."""
    if any("\u0900" <= ch <= "\u097f" for ch in text):
        return "hi"
    return "en"


def select_supertonic_voice(
    requested_voice: str,
    *,
    default_voice: str = DEFAULT_SUPERTONIC_VOICE,
) -> str:
    """Return a valid Supertonic preset, ignoring non-Supertonic voice IDs."""
    if requested_voice in DEFAULT_SUPERTONIC_VOICES:
        return requested_voice
    env_voice = os.environ.get("AURA_SUPERTONIC_VOICE", "").strip()
    if env_voice in DEFAULT_SUPERTONIC_VOICES:
        return env_voice
    if default_voice in DEFAULT_SUPERTONIC_VOICES:
        return default_voice
    return DEFAULT_SUPERTONIC_VOICE


def resolve_supertonic_model_dir(model_dir: str | Path | None = None) -> Path:
    """Resolve the pinned local Supertonic 3 directory regardless of working directory."""
    if model_dir is not None:
        return Path(model_dir)
    env_dir = os.environ.get("AURA_SUPERTONIC_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    import sys

    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        user_candidate = Path(local_app_data) / "AURA AI" / "models" / "supertonic-3"
        if user_candidate.exists():
            return user_candidate
    if getattr(sys, "frozen", False):
        exe_candidate = Path(sys.executable).resolve().parent / "models" / "supertonic-3"
        if exe_candidate.exists():
            return exe_candidate
    cwd_candidate = Path("models/supertonic-3")
    if cwd_candidate.exists():
        return cwd_candidate
    if getattr(sys, "frozen", False) and local_app_data:
        return Path(local_app_data) / "AURA AI" / "models" / "supertonic-3"
    return Path(__file__).resolve().parents[3] / "models" / "supertonic-3"


class SupertonicOfflineTtsProvider:
    """Lazy-loading local offline TextToSpeechProvider backed by Supertonic 3 ONNX."""

    def __init__(
        self,
        *,
        model_dir: str | Path | None = None,
        default_voice: str = DEFAULT_SUPERTONIC_VOICE,
        total_steps: int = 8,
        default_speed: float = 1.05,
        fallback_provider: Any | None = None,
    ) -> None:
        self._model_dir = model_dir
        self._default_voice = default_voice
        self._total_steps = max(1, total_steps)
        self._default_speed = max(0.5, min(2.0, default_speed))
        self._fallback = fallback_provider

        self._engine: Any | None = None
        self._sample_rate: int = 44100
        self._style_cache: dict[str, Any] = {}
        self._engine_lock = threading.Lock()
        self._stop_event = threading.Event()

    def list_voices(self) -> Sequence[str]:
        return DEFAULT_SUPERTONIC_VOICES

    def _get_or_load_engine(self) -> tuple[Any, int]:
        with self._engine_lock:
            if self._engine is not None:
                return self._engine, self._sample_rate
            if not is_package_available("supertonic"):
                raise RuntimeError("supertonic package is not installed in this environment.")
            resolved_dir = resolve_supertonic_model_dir(self._model_dir)
            if not resolved_dir.exists():
                raise FileNotFoundError(f"Supertonic 3 model directory not found: {resolved_dir}")

            from supertonic import TTS

            engine = TTS(
                model="supertonic-3",
                model_dir=str(resolved_dir),
                auto_download=False,
            )
            self._engine = engine
            self._sample_rate = int(getattr(engine, "sample_rate", 44100))
            return self._engine, self._sample_rate

    def _synthesize_audio(
        self,
        text: str,
        *,
        voice_name: str,
        lang: str,
        speed: float,
    ) -> tuple[Any, int]:
        engine, sample_rate = self._get_or_load_engine()
        with self._engine_lock:
            style = self._style_cache.get(voice_name)
            if style is None:
                style = engine.get_voice_style(voice_name=voice_name)
                self._style_cache[voice_name] = style
            steps_env = os.environ.get("AURA_SUPERTONIC_STEPS", "").strip()
            steps = (
                int(steps_env) if steps_env.isdigit() and int(steps_env) >= 1 else self._total_steps
            )
            wav, _duration = engine.synthesize(
                text=text,
                voice_style=style,
                total_steps=steps,
                speed=speed,
                lang=lang,
            )
        return wav, sample_rate

    def _play_audio(self, wav: Any, sample_rate: int, volume: float) -> None:
        if not (is_package_available("sounddevice") and is_package_available("numpy")):
            raise RuntimeError("sounddevice and numpy are required for Supertonic playback.")
        import numpy as np
        import sounddevice as sd

        audio = np.asarray(wav, dtype=np.float32).reshape(-1)
        if audio.size == 0 or self._stop_event.is_set():
            return
        clamped_vol = max(0.0, min(1.0, volume))
        if clamped_vol != 1.0:
            audio = np.clip(audio * clamped_vol, -1.0, 1.0)

        block_frames = max(1024, int(sample_rate * 0.05))
        with sd.OutputStream(samplerate=sample_rate, channels=1, dtype="float32") as out:
            for start in range(0, len(audio), block_frames):
                if self._stop_event.is_set():
                    break
                out.write(audio[start : start + block_frames].reshape(-1, 1))

    async def speak(
        self,
        text: str,
        *,
        voice: str = "default",
        rate: int = 175,
        volume: float = 1.0,
    ) -> None:
        self.stop_speaking()
        self._stop_event.clear()

        voice_name = select_supertonic_voice(voice, default_voice=self._default_voice)
        lang = select_supertonic_lang(text)
        speed = max(0.7, min(1.5, (rate / 175.0) * self._default_speed))

        try:
            wav, sample_rate = await asyncio.to_thread(
                self._synthesize_audio,
                text,
                voice_name=voice_name,
                lang=lang,
                speed=speed,
            )
            if self._stop_event.is_set():
                return
            await asyncio.to_thread(self._play_audio, wav, sample_rate, volume)
        except Exception as exc:
            if self._stop_event.is_set():
                return
            if self._fallback is not None:
                logger.warning("Supertonic 3 failed (%s); falling back to local TTS.", exc)
                await self._fallback.speak(
                    text,
                    voice="default",
                    rate=rate,
                    volume=volume,
                )
                return
            raise

    def stop_speaking(self) -> None:
        self._stop_event.set()
        if self._fallback is not None:
            try:
                self._fallback.stop_speaking()
            except Exception:
                logger.debug("Ignored best-effort voice cleanup error.", exc_info=True)
