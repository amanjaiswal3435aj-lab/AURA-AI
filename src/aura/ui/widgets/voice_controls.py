"""Voice input and text-to-speech controls with push-to-talk, VAD, and interruption."""

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from aura.voice.contracts import AudioInputDevice, VoiceActivityState, VoiceSessionSnapshot

_DISABLED_TOOLTIP = "Voice input and TTS are disabled (no voice backend attached; Phase 11)."


@runtime_checkable
class VoiceBackend(Protocol):
    """Optional audio/voice backend interface for desktop voice controls."""

    def start_listening(self) -> None:
        """Begin capturing microphone input."""
        ...

    def stop_listening(self) -> None:
        """Stop capturing microphone input."""
        ...

    def speak(self, text: str) -> None:
        """Synthesize text to speech asynchronously."""
        ...


def _format_single_line_label(raw: str) -> str:
    cleaned = " ".join(part.strip() for part in str(raw or "").splitlines() if part.strip())
    return " ".join(cleaned.split())


class VoiceControlsWidget(QWidget):
    """Compact two-row push-to-talk and voice playback bar with visible state and barge-in."""

    transcript_received = Signal(str)
    listening_toggled = Signal(bool)
    tts_toggled = Signal(bool)
    push_to_talk_pressed = Signal()
    push_to_talk_released = Signal()
    interrupt_requested = Signal()
    microphone_selected = Signal(str)
    voice_selected = Signal(str)
    vad_toggled = Signal(bool)
    wake_word_toggled = Signal(bool)

    def __init__(
        self,
        backend: VoiceBackend | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._backend: VoiceBackend | None = None
        self._listening = False
        self._recording = False
        self._tts_enabled = False
        self._syncing_controls = False

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(6)

        self._mic_button = QPushButton("Mic: Off")
        self._mic_button.setCheckable(True)
        self._mic_button.clicked.connect(self._on_mic_clicked)
        action_row.addWidget(self._mic_button)

        self._ptt_button = QPushButton("Push to Talk")
        self._ptt_button.setEnabled(False)
        self._ptt_button.pressed.connect(self._on_ptt_pressed)
        self._ptt_button.released.connect(self._on_ptt_released)
        action_row.addWidget(self._ptt_button)

        self._interrupt_button = QPushButton("Stop Voice")
        self._interrupt_button.setEnabled(False)
        self._interrupt_button.clicked.connect(self._on_interrupt_clicked)
        action_row.addWidget(self._interrupt_button)

        self._tts_button = QPushButton("TTS: Off")
        self._tts_button.setCheckable(True)
        self._tts_button.clicked.connect(self._on_tts_clicked)
        action_row.addWidget(self._tts_button)

        self._status_label = QLabel("Voice disabled (Phase 11)")
        self._status_label.setProperty("role", "muted")
        self._status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._status_label.setMinimumWidth(60)
        action_row.addWidget(self._status_label, 1)
        outer.addLayout(action_row)

        device_row = QHBoxLayout()
        device_row.setContentsMargins(0, 0, 0, 0)
        device_row.setSpacing(6)

        self._mic_combo = QComboBox()
        self._mic_combo.setEnabled(False)
        self._mic_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._mic_combo.setMinimumWidth(260)
        self._mic_combo.setMaximumWidth(420)
        if self._mic_combo.view() is not None:
            self._mic_combo.view().setMinimumWidth(420)
            self._mic_combo.view().setWordWrap(False)
        self._mic_combo.addItem("Default Mic", "default")
        self._mic_combo.currentIndexChanged.connect(self._on_mic_combo_changed)
        device_row.addWidget(self._mic_combo)

        self._voice_combo = QComboBox()
        self._voice_combo.setEnabled(False)
        self._voice_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self._voice_combo.setMinimumContentsLength(10)
        self._voice_combo.setMaximumWidth(170)
        self._voice_combo.addItem("default", "default")
        self._voice_combo.currentIndexChanged.connect(self._on_voice_combo_changed)
        device_row.addWidget(self._voice_combo)

        self._vad_checkbox = QCheckBox("VAD")
        self._vad_checkbox.setEnabled(False)
        self._vad_checkbox.setChecked(False)
        self._vad_checkbox.toggled.connect(self._on_vad_toggled)
        device_row.addWidget(self._vad_checkbox)

        self._wake_word_checkbox = QCheckBox("Wake Word")
        self._wake_word_checkbox.setEnabled(False)
        self._wake_word_checkbox.setChecked(False)
        self._wake_word_checkbox.toggled.connect(self._on_wake_word_toggled)
        device_row.addWidget(self._wake_word_checkbox)
        device_row.addStretch(1)
        outer.addLayout(device_row)

        self.set_backend(backend)

    @property
    def is_available(self) -> bool:
        """Return whether a voice backend is currently attached."""
        return self._backend is not None

    @property
    def is_listening(self) -> bool:
        """Return whether voice capture or push-to-talk recording is active."""
        return self._listening or self._recording

    @property
    def is_recording(self) -> bool:
        """Return whether push-to-talk recording is currently active."""
        return self._recording

    @property
    def is_tts_enabled(self) -> bool:
        """Return whether assistant replies should be spoken automatically."""
        return self._tts_enabled

    @property
    def vad_enabled(self) -> bool:
        """Return whether optional VAD mode is enabled."""
        return self._vad_checkbox.isChecked()

    @property
    def wake_word_enabled(self) -> bool:
        """Return whether optional wake-word listening is enabled."""
        return self._wake_word_checkbox.isChecked()

    @property
    def status_text(self) -> str:
        """Return current visible voice/microphone status text."""
        return self._status_label.text()

    def set_backend(self, backend: VoiceBackend | None) -> None:
        """Attach or detach a VoiceBackend and update control enabled state honestly."""
        self._backend = backend
        self._listening = False
        self._recording = False
        self._tts_enabled = False
        self._syncing_controls = True
        try:
            if backend is None:
                self._mic_button.setChecked(False)
                self._tts_button.setChecked(False)
                self._mic_button.setEnabled(False)
                self._tts_button.setEnabled(False)
                self._ptt_button.setEnabled(False)
                self._interrupt_button.setEnabled(False)
                self._mic_combo.setEnabled(False)
                self._voice_combo.setEnabled(False)
                self._vad_checkbox.setChecked(False)
                self._vad_checkbox.setEnabled(False)
                self._wake_word_checkbox.setChecked(False)
                self._wake_word_checkbox.setEnabled(False)
                self._mic_button.setText("Mic: Unavailable")
                self._tts_button.setText("TTS: Unavailable")
                self._mic_button.setToolTip(_DISABLED_TOOLTIP)
                self._tts_button.setToolTip(_DISABLED_TOOLTIP)
                self._ptt_button.setToolTip(_DISABLED_TOOLTIP)
                self._interrupt_button.setToolTip(_DISABLED_TOOLTIP)
                self._status_label.setText("Voice disabled (Phase 11)")
                return

            self._mic_button.setEnabled(True)
            self._tts_button.setEnabled(True)
            self._ptt_button.setEnabled(True)
            self._interrupt_button.setEnabled(True)
            self._mic_combo.setEnabled(True)
            self._voice_combo.setEnabled(True)
            self._vad_checkbox.setEnabled(True)
            self._wake_word_checkbox.setEnabled(True)
            self._mic_button.setChecked(False)
            self._tts_button.setChecked(False)
            self._mic_button.setText("Mic: Off")
            self._tts_button.setText("TTS: Off")
            self._mic_button.setToolTip("Toggle microphone capture")
            self._tts_button.setToolTip("Toggle text-to-speech playback")
            self._ptt_button.setToolTip("Hold to record speech")
            self._interrupt_button.setToolTip("Stop active voice playback or capture")
            self._status_label.setText("Push-to-talk ready (IDLE)")
        finally:
            self._syncing_controls = False

    def apply_session_snapshot(self, snapshot: VoiceSessionSnapshot) -> None:
        """Update UI device lists, voice selection, VAD/wake-word badges, and recording state."""
        self._syncing_controls = True
        try:
            if snapshot.available_microphones:
                self._mic_combo.clear()
                max_len = len("Default Mic")
                for mic in snapshot.available_microphones:
                    label = _format_single_line_label(mic.name)
                    max_len = max(max_len, len(label))
                    self._mic_combo.addItem(label, mic.device_id)
                if self._mic_combo.view() is not None:
                    popup_w = max(420, min(720, max_len * 8 + 48))
                    self._mic_combo.view().setMinimumWidth(popup_w)
                if snapshot.selected_microphone_id:
                    idx = self._mic_combo.findData(snapshot.selected_microphone_id)
                    if idx >= 0:
                        self._mic_combo.setCurrentIndex(idx)
                self._mic_combo.setToolTip(self._mic_combo.currentText())

            if snapshot.available_voices:
                self._voice_combo.clear()
                for v in snapshot.available_voices:
                    self._voice_combo.addItem(v, v)
                idx_v = self._voice_combo.findData(snapshot.tts_voice)
                if idx_v >= 0:
                    self._voice_combo.setCurrentIndex(idx_v)
                self._voice_combo.setToolTip(self._voice_combo.currentText())

            self._vad_checkbox.setChecked(snapshot.vad_enabled)
            self._wake_word_checkbox.setChecked(snapshot.wake_word_enabled)
            self._recording = snapshot.state == VoiceActivityState.RECORDING
            self._mic_button.setChecked(self._recording or self._listening)
            self._mic_button.setText("Mic: Recording" if self._recording else "Mic: Off")

            if snapshot.wake_word_enabled:
                mode_tag = " | Wake-word ON"
            elif snapshot.vad_enabled:
                mode_tag = " | VAD"
            else:
                mode_tag = " | PTT"
            status_msg = f"State: {snapshot.state.value.upper()}{mode_tag}"
            self._status_label.setText(status_msg)
            self._status_label.setToolTip(status_msg)
        finally:
            self._syncing_controls = False

    def set_devices_and_voices(
        self,
        devices: Sequence[AudioInputDevice],
        voices: Sequence[str],
        *,
        selected_mic_id: str | None = None,
        selected_voice: str = "default",
    ) -> None:
        """Populate microphone and TTS voice selectors without emitting change signals."""
        self._syncing_controls = True
        try:
            self._mic_combo.clear()
            max_len = len("Default Mic")
            for dev in devices:
                label = _format_single_line_label(dev.name)
                max_len = max(max_len, len(label))
                self._mic_combo.addItem(label, dev.device_id)
            if self._mic_combo.view() is not None:
                popup_w = max(420, min(720, max_len * 8 + 48))
                self._mic_combo.view().setMinimumWidth(popup_w)
            if selected_mic_id:
                idx = self._mic_combo.findData(selected_mic_id)
                if idx >= 0:
                    self._mic_combo.setCurrentIndex(idx)
            self._mic_combo.setToolTip(self._mic_combo.currentText())

            self._voice_combo.clear()
            for v in voices:
                self._voice_combo.addItem(v, v)
            idx_v = self._voice_combo.findData(selected_voice)
            if idx_v >= 0:
                self._voice_combo.setCurrentIndex(idx_v)
            self._voice_combo.setToolTip(self._voice_combo.currentText())
        finally:
            self._syncing_controls = False

    def _on_ptt_pressed(self) -> None:
        if self._backend is None or self._syncing_controls:
            return
        self._recording = True
        self._mic_button.setChecked(True)
        self._mic_button.setText("Mic: Recording")
        self._status_label.setText("Recording (Push-to-Talk active)...")
        self.push_to_talk_pressed.emit()

    def _on_ptt_released(self) -> None:
        if self._backend is None or self._syncing_controls:
            return
        self._recording = False
        self._mic_button.setChecked(False)
        self._mic_button.setText("Mic: Off")
        self._status_label.setText("Transcribing...")
        self.push_to_talk_released.emit()

    def _on_interrupt_clicked(self) -> None:
        if self._backend is None or self._syncing_controls:
            return
        self._recording = False
        self._listening = False
        self._mic_button.setChecked(False)
        self._mic_button.setText("Mic: Off")
        self._status_label.setText("Interrupted")
        self.interrupt_requested.emit()

    def _on_mic_combo_changed(self, index: int) -> None:
        if self._syncing_controls or index < 0:
            return
        self._mic_combo.setToolTip(self._mic_combo.currentText())
        dev_id = str(self._mic_combo.itemData(index) or "")
        if dev_id:
            self.microphone_selected.emit(dev_id)

    def _on_voice_combo_changed(self, index: int) -> None:
        if self._syncing_controls or index < 0:
            return
        self._voice_combo.setToolTip(self._voice_combo.currentText())
        voice_name = str(self._voice_combo.itemData(index) or "")
        if voice_name:
            self.voice_selected.emit(voice_name)

    def _on_vad_toggled(self, checked: bool) -> None:
        if self._syncing_controls:
            return
        self.vad_toggled.emit(bool(checked))

    def _on_wake_word_toggled(self, checked: bool) -> None:
        if self._syncing_controls:
            return
        self.wake_word_toggled.emit(bool(checked))

    def _on_mic_clicked(self, checked: bool) -> None:
        if self._backend is None or self._syncing_controls:
            return
        self._listening = bool(checked)
        if checked:
            self._backend.start_listening()
            self._mic_button.setText("Mic: Listening")
            self._status_label.setText("Listening...")
        else:
            self._backend.stop_listening()
            self._mic_button.setText("Mic: Off")
            self._status_label.setText("Voice idle")
        self.listening_toggled.emit(self._listening)

    def _on_tts_clicked(self, checked: bool) -> None:
        if self._backend is None or self._syncing_controls:
            return
        self._tts_enabled = bool(checked)
        self._tts_button.setText("TTS: On" if checked else "TTS: Off")
        self.tts_toggled.emit(self._tts_enabled)

    def deliver_transcript(self, text: str) -> None:
        """Emit recognized speech text into the chat composer."""
        cleaned = text.strip()
        if cleaned:
            self._status_label.setText("Transcript captured")
            self.transcript_received.emit(cleaned)

    def speak_if_enabled(self, text: str) -> bool:
        """Forward assistant text to the TTS backend when TTS is enabled."""
        if not self._tts_enabled or self._backend is None or not text.strip():
            return False
        self._backend.speak(text)
        return True
