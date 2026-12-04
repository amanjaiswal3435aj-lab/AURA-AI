"""Voice input and text-to-speech controls with pluggable backend hooks."""

from typing import Protocol, runtime_checkable

from PySide6.QtCore import Signal
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget


@runtime_checkable
class VoiceBackend(Protocol):
    """Optional audio/voice backend interface connected in later voice phases."""

    def start_listening(self) -> None:
        """Begin capturing microphone input."""
        ...

    def stop_listening(self) -> None:
        """Stop capturing microphone input."""
        ...

    def speak(self, text: str) -> None:
        """Synthesize text to speech asynchronously."""
        ...


class VoiceControlsWidget(QWidget):
    """Compact voice toggle bar for microphone capture and TTS playback."""

    listening_toggled = Signal(bool)
    tts_toggled = Signal(bool)
    transcript_received = Signal(str)

    def __init__(
        self,
        backend: VoiceBackend | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._backend = backend
        self._listening = False
        self._tts_enabled = False

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)

        self._mic_button = QPushButton("Mic: Off")
        self._mic_button.setCheckable(True)
        self._mic_button.clicked.connect(self._on_mic_clicked)
        layout.addWidget(self._mic_button)

        self._tts_button = QPushButton("TTS: Off")
        self._tts_button.setCheckable(True)
        self._tts_button.clicked.connect(self._on_tts_clicked)
        layout.addWidget(self._tts_button)

        self._status_label = QLabel("Voice idle")
        self._status_label.setProperty("role", "muted")
        layout.addWidget(self._status_label)

    @property
    def is_listening(self) -> bool:
        """Return whether voice capture is currently active."""
        return self._listening

    @property
    def is_tts_enabled(self) -> bool:
        """Return whether assistant replies should be spoken automatically."""
        return self._tts_enabled

    def set_backend(self, backend: VoiceBackend | None) -> None:
        """Attach or replace the optional voice backend."""
        self._backend = backend

    def _on_mic_clicked(self, checked: bool) -> None:
        self._listening = checked
        self._mic_button.setText("Mic: Listening" if checked else "Mic: Off")
        if self._backend is not None:
            if checked:
                self._backend.start_listening()
                self._status_label.setText("Listening...")
            else:
                self._backend.stop_listening()
                self._status_label.setText("Voice idle")
        else:
            self._status_label.setText(
                "Voice capture ready (no audio device attached)"
                if checked
                else "Voice idle"
            )
        self.listening_toggled.emit(checked)

    def _on_tts_clicked(self, checked: bool) -> None:
        self._tts_enabled = checked
        self._tts_button.setText("TTS: On" if checked else "TTS: Off")
        self.tts_toggled.emit(checked)

    def deliver_transcript(self, text: str) -> None:
        """Emit recognized speech text into the chat composer."""
        cleaned = text.strip()
        if cleaned:
            self._status_label.setText("Transcript captured")
            self.transcript_received.emit(cleaned)

    def speak_if_enabled(self, text: str) -> bool:
        """Forward assistant text to the TTS backend when TTS is enabled."""
        if not self._tts_enabled or not text.strip():
            return False
        if self._backend is not None:
            self._backend.speak(text)
            return True
        return False
