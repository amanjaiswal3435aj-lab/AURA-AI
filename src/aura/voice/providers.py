"""Optional real audio capture, offline STT, and local TTS provider adapters."""

import asyncio
import importlib.util
import io
import logging
import wave
from collections.abc import Callable, Sequence

from aura.voice.contracts import AudioInputDevice, TranscriptionResult

logger = logging.getLogger(__name__)


def is_package_available(package_name: str) -> bool:
    """Return whether an optional third-party package can be imported."""
    return importlib.util.find_spec(package_name) is not None


def pcm16_to_wav_buffer(
    pcm_bytes: bytes,
    *,
    sample_rate: int = 16000,
    channels: int = 1,
) -> io.BytesIO:
    """Wrap raw 16-bit signed PCM audio bytes into an in-memory WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    buf.seek(0)
    return buf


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
        try:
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
            if items:
                return tuple(items)
        except Exception as exc:
            logger.warning("sounddevice device enumeration failed (%s); using default.", exc)
        return (
            AudioInputDevice(
                device_id="default",
                name="System Default Microphone (audio query fallback)",
                is_default=True,
                max_input_channels=1,
                default_sample_rate=16000.0,
            ),
        )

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
            raw = (
                bytes(indata)
                if isinstance(indata, (bytes, bytearray, memoryview))
                else (getattr(indata, "tobytes", lambda: b"")())
            )
            if isinstance(raw, bytes):
                self._handle_pcm_chunk(raw)

        resolved_device: int | str | None = None
        if device_id and device_id != "default":
            resolved_device = int(device_id) if device_id.isdigit() else device_id

        try:
            stream = sd.RawInputStream(
                samplerate=sample_rate,
                channels=channels,
                dtype="int16",
                device=resolved_device,
                callback=_callback,
            )
            stream.start()
            self._stream = stream
        except Exception:
            self._active = False
            self._stream = None
            self._on_chunk = None
            raise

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
        sample_rate: int = 16000,
        channels: int = 1,
    ) -> None:
        self._model_size = model_size
        self._device = device
        self._compute_type = compute_type
        self._sample_rate = sample_rate
        self._channels = channels
        self._model: object | None = None

    @property
    def is_offline(self) -> bool:
        return True

    def _get_or_load_model(self) -> object | None:
        if self._model is not None:
            return self._model
        if not is_package_available("faster_whisper"):
            return None
        try:
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]

            self._model = WhisperModel(
                self._model_size,
                device=self._device,
                compute_type=self._compute_type,
            )
        except Exception as exc:
            logger.warning("faster-whisper model load failed (%s); degrading to empty STT.", exc)
            return None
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

        wav_stream = (
            io.BytesIO(audio_bytes)
            if audio_bytes[:4] == b"RIFF"
            else pcm16_to_wav_buffer(
                audio_bytes,
                sample_rate=self._sample_rate,
                channels=self._channels,
            )
        )

        def _run_whisper() -> str:
            transcribe_fn = model.transcribe
            segments, _info = transcribe_fn(wav_stream, language=language)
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


def _co_init_if_available() -> object | None:
    """Initialize Windows COM on worker threads when comtypes or pythoncom is present."""
    if is_package_available("comtypes"):
        import comtypes  # type: ignore[import-not-found]

        comtypes.CoInitialize()
        return comtypes
    if is_package_available("pythoncom"):
        import pythoncom  # type: ignore[import-not-found]

        pythoncom.CoInitialize()
        return pythoncom
    return None


def _co_uninit(com_mod: object | None) -> None:
    if com_mod is None:
        return
    uninit = getattr(com_mod, "CoUninitialize", None)
    if callable(uninit):
        try:
            uninit()
        except Exception as exc:
            logger.debug("COM CoUninitialize cleanup failed: %s", exc)


class LocalTtsAdapter:
    """Local TTS adapter using pyttsx3 when installed, with voice selection and barge-in."""

    def __init__(
        self,
        voices: Sequence[str] | None = None,
        *,
        use_system_backend: bool = True,
    ) -> None:
        self._voices = tuple(voices) if voices else ("default", "local-sapi")
        self._use_system_backend = bool(use_system_backend)
        self._engine: object | None = None
        self._speaking = False
        self._active_task: asyncio.Task[None] | None = None
        self.spoken_items: list[tuple[str, str]] = []

    def list_voices(self) -> Sequence[str]:
        if self._voices and self._voices != ("default", "local-sapi"):
            return self._voices
        if self._use_system_backend and is_package_available("pyttsx3"):
            com_mod = None
            try:
                import pyttsx3  # type: ignore[import-not-found]

                com_mod = _co_init_if_available()
                engine = pyttsx3.init()
                raw_voices = engine.getProperty("voices") or []
                names = [
                    str(getattr(v, "name", None) or getattr(v, "id", "voice")) for v in raw_voices
                ]
                if names:
                    return tuple(names)
            except Exception as exc:
                logger.warning("pyttsx3 voice listing failed (%s); falling back to defaults.", exc)
            finally:
                _co_uninit(com_mod)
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
                except Exception as exc:
                    logger.warning("Local TTS stop() failed: %s", exc)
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
            if self._use_system_backend and is_package_available("pyttsx3"):
                import pyttsx3  # type: ignore[import-not-found]

                def _run_pyttsx3() -> None:
                    com_mod = _co_init_if_available()
                    try:
                        eng = pyttsx3.init()
                        self._engine = eng
                        if voice and voice != "default":
                            target = voice.strip().lower()
                            for candidate in eng.getProperty("voices") or []:
                                cname = str(getattr(candidate, "name", "") or "").lower()
                                cid = str(getattr(candidate, "id", "") or "").lower()
                                if target in (cname, cid) or target in cname:
                                    eng.setProperty("voice", candidate.id)
                                    break
                        eng.setProperty("rate", rate)
                        eng.setProperty("volume", max(0.0, min(1.0, volume)))
                        eng.say(cleaned)
                        eng.runAndWait()
                    finally:
                        self._engine = None
                        _co_uninit(com_mod)

                await asyncio.to_thread(_run_pyttsx3)
            else:
                await asyncio.sleep(0)
            self.spoken_items.append((voice, cleaned))
        finally:
            self._speaking = False
            self._engine = None
            self._active_task = None
