"""Live voice and TTS backend bridge for AURA AI desktop controls."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import tempfile
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger("aura.voice.desktop_backend")


class DesktopVoiceBackend:
    """Thread-safe voice backend connecting capture/STT and TTS to VoiceControlsWidget."""

    def __init__(
        self,
        voice_service: Any | None = None,
        on_transcript: Callable[[str], None] | None = None,
        default_voice: str = "en-US-AriaNeural",
    ) -> None:
        self._voice_service = voice_service
        self._on_transcript = on_transcript
        self._voice = default_voice
        self._microphone_id: str | None = None
        self._listening = False
        self._lock = threading.Lock()
        self._speech_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._active_proc: subprocess.Popen[bytes] | None = None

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
        with self._lock:
            proc = self._active_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError as exc:
                logger.debug("Speech process terminate skipped: %s", exc)
        logger.debug("Speech playback interrupted")

    def speak(self, text: str) -> None:
        """Synthesize and play assistant text in a background worker without blocking Qt UI."""
        cleaned = text.strip()
        if not cleaned:
            return
        self.interrupt_speech()
        self._stop_event.clear()
        thread = threading.Thread(
            target=self._synthesize_worker,
            args=(cleaned,),
            name="aura-tts-worker",
            daemon=True,
        )
        with self._lock:
            self._speech_thread = thread
        thread.start()

    def _synthesize_worker(self, text: str) -> None:
        with self._lock:
            voice = self._voice

        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
                tmp_path = Path(tmp.name)

            if self._stop_event.is_set():
                return

            asyncio.run(self._synth_edge_tts(text=text, voice=voice, out_path=tmp_path))
            if self._stop_event.is_set():
                return

            if tmp_path.exists() and tmp_path.stat().st_size > 0:
                self._play_audio_file(tmp_path)
                return

            logger.warning("edge-tts returned empty output; falling back to offline TTS")
            self._speak_offline_fallback(text)
        except Exception as exc:
            if self._stop_event.is_set():
                return
            logger.warning("edge-tts failed (%s); falling back to offline TTS", exc)
            self._speak_offline_fallback(text)
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError as cleanup_err:
                    logger.debug("Temporary TTS file cleanup skipped: %s", cleanup_err)

    def _play_audio_file(self, audio_path: Path) -> None:
        """Play synthesized audio via Windows MediaPlayer COM automation in a child process."""
        escaped_path = str(audio_path).replace("'", "''")
        ps_cmd = (
            "$wmp = New-Object -ComObject WMPlayer.OCX; "
            f"$wmp.URL = '{escaped_path}'; "
            "$wmp.controls.play(); "
            "while ($wmp.playState -ne 1 -and $wmp.playState -ne 8) { "
            "Start-Sleep -Milliseconds 100 }"
        )
        proc = subprocess.Popen(
            ["powershell.exe", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_cmd],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        with self._lock:
            self._active_proc = proc
        try:
            while proc.poll() is None:
                if self._stop_event.is_set():
                    proc.terminate()
                    break
                self._stop_event.wait(timeout=0.05)
        finally:
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None

    def _speak_offline_fallback(self, text: str) -> None:
        """Speak locally using pyttsx3 when edge-tts is unavailable."""
        if self._stop_event.is_set():
            return
        try:
            import pyttsx3

            engine = pyttsx3.init()
            engine.say(text)
            engine.runAndWait()
            engine.stop()
        except Exception as exc:
            logger.warning("Offline pyttsx3 fallback failed: %s", exc)

    @staticmethod
    async def _synth_edge_tts(text: str, voice: str, out_path: Path, retries: int = 2) -> None:
        import edge_tts

        last_err: Exception | None = None
        for attempt in range(1, retries + 1):
            try:
                communicate = edge_tts.Communicate(text=text, voice=voice)
                await communicate.save(str(out_path))
                return
            except Exception as exc:
                last_err = exc
                logger.debug("edge-tts attempt %d/%d failed: %s", attempt, retries, exc)
                if attempt < retries:
                    await asyncio.sleep(0.25 * attempt)
        if last_err is not None:
            raise last_err
