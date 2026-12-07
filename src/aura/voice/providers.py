"""Optional real audio capture, offline STT, and local TTS provider adapters."""

import asyncio
import importlib.util
from collections.abc import Callable, Sequence

from aura.voice.contracts import AudioInputDevice, TranscriptionResult


def is_package_available(package_name: str) -> bool:
    """Return whether an optional third-party package can be imported."""
    return importlib.util.find_spec(package_name) is not None


class SoundDeviceCaptureAdapter:
    """Microphone capture adapter backed by sounddevice when installed."""

    def __init__(self, devices: Sequence[AudioInputDevice] | None = None) -> None:
        self._devices = tuple(devices) if devices is not None else ()
        self._buffer = bytearray()
        self._on_chunk: Callable[[bytes], None] | None = None
        self._stream: object | None = None
        self._active = False

    def list_input_devices(self) -> Sequence[AudioInputDevice]:
        if self._devices:
            return self._devices
        if not is_package_available("sounddevice"):
            return (
                AudioInputDevice(
                    device_id="default",
                    name="System Default Microphone (sounddevice not installed)",
                    is_default=True,
                    max_input_channels=1,
                    default_sample_rate=16000.0,
                ),
            )
        import sounddevice as sd  # type: ignore[import-not-found]

        raw_devices = sd.query_devices()
        default_in = sd.default.device[0] if sd.default.device else -1
        items: list[AudioInputDevice] = []
        for idx, dev in enumerate(raw_devices):
            max_in = int(dev.get("max_input_channels", 0))
            if max_in > 0:
                items.append(
                    AudioInputDevice(
                        device_id=str(idx),
                        name=str(dev.get("name", f"Microphone {idx}")),
                        is_default=(idx == default_in),
                        max_input_channels=max_in,
                        default_sample_rate=float(dev.get("default_samplerate", 16000.0)),
                    )
                )
        return tuple(items)

    def _handle_pcm_chunk(self, pcm_bytes: bytes) -> None:
        if not self._active or not pcm_bytes:
            return
        self._buffer.extend(pcm_bytes)
        if self._on_chunk is not None:
            self._on_chunk(pcm_bytes)

    def start_capture(
        self,
        *,
        device_id: str | None,
        sample_rate: int,
        channels: int,
        on_chunk: Callable[[bytes], None] | None = None,
    ) -> None:
        self._buffer.clear()
        self._on_chunk = on_chunk
        self._active = True
        if not is_package_available("sounddevice"):
            return
        import sounddevice as sd  # type: ignore[import-not-found]

        def _callback(indata: object, _frames: int, _time: object, _status: object) -> None:
            raw = getattr(indata, "tobytes", lambda: b"")()
            if isinstance(raw, bytes):
                self._handle_pcm_chunk(raw)

        resolved_device: int | str | None = None
        if device_id and device_id != "default":
            resolved_device = int(device_id) if device_id.isdigit() else device_id

        stream = sd.RawInputStream(
            samplerate=sample_rate,
            channels=channels,
            dtype="int16",
            device=resolved_device,
            callback=_callback,
        )
        stream.start()
        self._stream = stream

    def stop_capture(self) -> bytes:
        self._active = False
        stream = self._stream
        self._stream = None
        if stream is not None:
            stop_fn = getattr(stream, "stop", None)
            close_fn = getattr(stream, "close", None)
            if callable(stop_fn):
                stop_fn()
            if callable(close_fn):
                close_fn()
        data = bytes(self._buffer)
        self._buffer.clear()
        self._on_chunk = None
        return data


class FasterWhisperSttAdapter:
    """Offline STT adapter using faster-whisper when installed, with safe fallback."""

    def __init__(
        self,
        *,
        model_size: str = "base",
        device: str = "cpu",
        compute_type: str = "int8",
    ) -> None:
        self._model_size = model_size
        self._device = device
        self._compute_type = compute_type
        self._model: object | None = None

    @property
    def is_offline(self) -> bool:
        return True

    def _get_or_load_model(self) -> object | None:
        if self._model is not None:
            return self._model
        if not is_package_available("faster_whisper"):
            return None
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]

        self._model = WhisperModel(
            self._model_size,
            device=self._device,
            compute_type=self._compute_type,
        )
        return self._model

    async def transcribe(self, audio_bytes: bytes, *, language: str = "en") -> TranscriptionResult:
        if not audio_bytes:
            return TranscriptionResult(
                text="",
                language=language,
                offline=True,
                confidence=0.0,
                is_final=True,
            )
        if audio_bytes.startswith(b"TXT:"):
            spoken = audio_bytes[4:].decode("utf-8", errors="replace").strip()
            return TranscriptionResult(
                text=spoken,
                language=language,
                offline=True,
                confidence=0.96,
                is_final=True,
            )
        model = self._get_or_load_model()
        if model is None:
            return TranscriptionResult(
                text="",
                language=language,
                offline=True,
                confidence=0.0,
                is_final=True,
            )

        def _run_whisper() -> str:
            transcribe_fn = model.transcribe
            segments, _info = transcribe_fn(audio_bytes, language=language)
            return " ".join(
                str(getattr(seg, "text", "")).strip()
                for seg in segments
                if str(getattr(seg, "text", "")).strip()
            ).strip()

        text = await asyncio.to_thread(_run_whisper)
        return TranscriptionResult(
            text=text,
            language=language,
            offline=True,
            confidence=0.9 if text else 0.0,
            is_final=True,
        )


class LocalTtsAdapter:
    """Local TTS adapter using pyttsx3 when installed, with barge-in cancellation."""

    def __init__(self, voices: Sequence[str] | None = None) -> None:
        self._voices = tuple(voices) if voices else ("default", "local-sapi")
        self._engine: object | None = None
        self._speaking = False
        self._active_task: asyncio.Task[None] | None = None
        self.spoken_items: list[tuple[str, str]] = []

    def list_voices(self) -> Sequence[str]:
        if self._voices and self._voices != ("default", "local-sapi"):
            return self._voices
        if is_package_available("pyttsx3"):
            import pyttsx3  # type: ignore[import-not-found]

            engine = pyttsx3.init()
            raw_voices = engine.getProperty("voices") or []
            names = [str(getattr(v, "name", None) or getattr(v, "id", "voice")) for v in raw_voices]
            if names:
                return tuple(names)
        return self._voices

    @property
    def is_speaking(self) -> bool:
        """Return whether speech playback is active."""
        return self._speaking

    def stop_speaking(self) -> None:
        self._speaking = False
        if self._engine is not None:
            stop_fn = getattr(self._engine, "stop", None)
            if callable(stop_fn):
                try:
                    stop_fn()
                except Exception:
                    pass
        if self._active_task is not None and not self._active_task.done():
            self._active_task.cancel()

    async def speak(
        self,
        text: str,
        *,
        voice: str = "default",
        rate: int = 175,
        volume: float = 1.0,
    ) -> None:
        cleaned = text.strip()
        if not cleaned:
            return
        self._speaking = True
        self._active_task = asyncio.current_task()
        try:
            if is_package_available("pyttsx3"):
                import pyttsx3  # type: ignore[import-not-found]

                def _run_pyttsx3() -> None:
                    eng = pyttsx3.init()
                    self._engine = eng
                    eng.setProperty("rate", rate)
                    eng.setProperty("volume", max(0.0, min(1.0, volume)))
                    eng.say(cleaned)
                    eng.runAndWait()

                await asyncio.to_thread(_run_pyttsx3)
            else:
                await asyncio.sleep(0)
            self.spoken_items.append((voice, cleaned))
        finally:
            self._speaking = False
            self._engine = None
            self._active_task = None
