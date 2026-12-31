from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import tempfile
import threading
import time
from collections.abc import Sequence
from pathlib import Path

from aura.voice.providers import is_package_available

logger = logging.getLogger(__name__)

DEFAULT_EDGE_VOICE = "en-US-AvaMultilingualNeural"

DEFAULT_EDGE_VOICES: tuple[str, ...] = (
    "en-US-AvaMultilingualNeural",
    "en-US-AndrewMultilingualNeural",
    "en-US-EmmaMultilingualNeural",
    "en-US-BrianMultilingualNeural",
    "en-IN-NeerjaExpressiveNeural",
)

DEFAULT_REGIONAL_EDGE_VOICE = "en-IN-NeerjaExpressiveNeural"


def _has_devanagari(text: str) -> bool:
    return any("\u0900" <= ch <= "\u097f" for ch in text)


def select_edge_voice(requested_voice: str, text: str) -> str:
    """Return requested voice, regional hint match, or the default MultilingualNeural voice."""
    cleaned = requested_voice.strip() if requested_voice else ""
    if cleaned and cleaned != "default":
        return cleaned

    allow_regional = os.environ.get("AURA_EDGE_ALLOW_REGIONAL", "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if allow_regional and _has_devanagari(text):
        override = os.environ.get("AURA_EDGE_REGIONAL_VOICE", "").strip()
        return override or DEFAULT_REGIONAL_EDGE_VOICE

    return DEFAULT_EDGE_VOICE


class EdgeTtsOnlineProvider:
    """Online TextToSpeechProvider backed by free edge-tts MultilingualNeural voices."""

    def __init__(
        self,
        *,
        default_voice: str = "default",
        retries: int = 2,
        synthesis_timeout_s: float = 15.0,
        playback_timeout_s: float = 60.0,
    ) -> None:
        self._default_voice = default_voice
        self._retries = max(1, retries)
        self._synthesis_timeout_s = max(1.0, synthesis_timeout_s)
        self._playback_timeout_s = max(5.0, playback_timeout_s)
        self._stop_event = threading.Event()

    def list_voices(self) -> Sequence[str]:
        return DEFAULT_EDGE_VOICES

    async def speak(
        self,
        text: str,
        *,
        voice: str = "default",
        rate: int = 175,
        volume: float = 1.0,
    ) -> None:
        if not is_package_available("edge_tts"):
            raise RuntimeError("edge-tts package is not installed.")
        import edge_tts

        self.stop_speaking()
        self._stop_event.clear()

        effective_default = self._default_voice
        if effective_default == "default":
            effective_default = os.environ.get("AURA_EDGE_VOICE", "").strip() or DEFAULT_EDGE_VOICE

        chosen_voice = select_edge_voice(
            voice if voice != "default" else effective_default,
            text,
        )
        rate_delta = max(-50, min(50, int(((rate - 175) / 175) * 100)))
        rate_str = f"{rate_delta:+d}%"

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
                tmp_path = tmp.name

            last_err: Exception | None = None
            for attempt in range(1, self._retries + 1):
                if self._stop_event.is_set():
                    return
                try:
                    communicate = edge_tts.Communicate(
                        text=text,
                        voice=chosen_voice,
                        rate=rate_str,
                    )
                    await asyncio.wait_for(
                        communicate.save(tmp_path),
                        timeout=self._synthesis_timeout_s,
                    )
                    last_err = None
                    break
                except Exception as exc:
                    if self._stop_event.is_set():
                        return
                    last_err = exc
                    if attempt < self._retries:
                        await asyncio.sleep(0.25 * attempt)
            if last_err is not None:
                raise last_err

            if self._stop_event.is_set():
                return
            if not tmp_path or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
                raise RuntimeError("edge-tts returned empty audio output.")

            await asyncio.to_thread(self._play_mp3, tmp_path, volume)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    Path(tmp_path).unlink(missing_ok=True)
                except OSError:
                    logger.debug("Ignored best-effort voice cleanup error.", exc_info=True)

    def _play_mp3(self, path: str, volume: float) -> None:
        clamped_vol = max(0.0, min(1.0, volume))
        if (
            is_package_available("av")
            and is_package_available("sounddevice")
            and is_package_available("numpy")
        ):
            try:
                self._play_with_sounddevice(path, clamped_vol)
                return
            except Exception as exc:
                logger.warning(
                    "sounddevice/av playback failed (%s); falling back to winmm MCI.",
                    exc,
                )

        self._play_with_winmm_mci(path, clamped_vol)

    def _play_with_sounddevice(self, path: str, volume: float) -> None:
        import av
        import numpy as np
        import sounddevice as sd

        chunks: list[np.ndarray] = []
        sample_rate = 24000
        with av.open(path) as container:
            if not container.streams.audio:
                raise RuntimeError("No audio stream found in synthesized MP3.")
            stream = container.streams.audio[0]
            sample_rate = int(stream.rate or 24000)
            resampler = av.AudioResampler(format="flt", layout="mono", rate=sample_rate)
            for frame in container.decode(stream):
                if self._stop_event.is_set():
                    return
                for resampled in resampler.resample(frame):
                    chunks.append(np.asarray(resampled.to_ndarray(), dtype=np.float32).reshape(-1))
            for resampled in resampler.resample(None):
                chunks.append(np.asarray(resampled.to_ndarray(), dtype=np.float32).reshape(-1))

        if not chunks or self._stop_event.is_set():
            return

        audio = np.concatenate(chunks)
        if volume != 1.0:
            audio = np.clip(audio * volume, -1.0, 1.0)

        block_frames = max(1024, int(sample_rate * 0.05))
        with sd.OutputStream(samplerate=sample_rate, channels=1, dtype="float32") as out:
            for start in range(0, len(audio), block_frames):
                if self._stop_event.is_set():
                    break
                out.write(audio[start : start + block_frames].reshape(-1, 1))

    def _play_with_winmm_mci(self, path: str, volume: float) -> None:
        if os.name != "nt" or not hasattr(ctypes, "windll"):
            raise RuntimeError("winmm MCI playback is only available on Windows.")
        winmm = ctypes.windll.winmm
        alias = f"aura_tts_{os.getpid()}_{threading.get_ident()}"

        def mci(cmd: str) -> str:
            buf = ctypes.create_unicode_buffer(256)
            err = winmm.mciSendStringW(cmd, buf, 255, 0)
            if err != 0:
                err_buf = ctypes.create_unicode_buffer(256)
                winmm.mciGetErrorStringW(err, err_buf, 255)
                raise RuntimeError(f"MCI error {err}: {err_buf.value}")
            return buf.value

        try:
            mci(f'open "{path}" type mpegvideo alias {alias}')
            vol_mci = int(volume * 1000)
            try:
                mci(f"setaudio {alias} volume to {vol_mci}")
            except RuntimeError:
                logger.debug("Ignored best-effort voice cleanup error.", exc_info=True)
            mci(f"play {alias} from 0")

            deadline = time.monotonic() + self._playback_timeout_s
            while time.monotonic() < deadline:
                if self._stop_event.is_set():
                    mci(f"stop {alias}")
                    break
                mode = mci(f"status {alias} mode").strip().lower()
                if mode != "playing":
                    break
                self._stop_event.wait(timeout=0.05)
        finally:
            try:
                mci(f"close {alias}")
            except Exception:
                logger.debug("Ignored best-effort voice cleanup error.", exc_info=True)

    def stop_speaking(self) -> None:
        self._stop_event.set()
