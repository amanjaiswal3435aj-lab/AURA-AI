"""Tests for Phase 11B push-to-talk UI controls and MainWindow integration."""

from pathlib import Path
from types import SimpleNamespace

from PySide6.QtWidgets import QApplication

from aura.ui.main_window import MainWindow
from aura.ui.widgets.voice_controls import VoiceControlsWidget
from aura.voice.contracts import AudioInputDevice, VoiceActivityState, VoiceSessionSnapshot


def _ensure_qapp() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


def test_voice_controls_push_to_talk_mic_voice_wake_word_and_interrupt(tmp_path: Path) -> None:
    _ = tmp_path
    _ensure_qapp()

    class _Backend:
        def start_listening(self) -> None:
            return None

        def stop_listening(self) -> None:
            return None

        def speak(self, text: str) -> None:
            _ = text

    ctrl = VoiceControlsWidget(backend=_Backend())
    assert ctrl.is_available is True
    assert ctrl.wake_word_enabled is False

    ptt_events: list[str] = []
    ctrl.push_to_talk_pressed.connect(lambda: ptt_events.append("press"))
    ctrl.push_to_talk_released.connect(lambda: ptt_events.append("release"))

    interrupted: list[bool] = []
    ctrl.interrupt_requested.connect(lambda: interrupted.append(True))

    wake_states: list[bool] = []
    ctrl.wake_word_toggled.connect(lambda w: wake_states.append(w))

    ctrl.set_devices_and_voices(
        devices=(
            AudioInputDevice(device_id="m0", name="Mic Zero", is_default=True),
            AudioInputDevice(device_id="m1", name="Mic One", is_default=False),
        ),
        voices=("default", "local-voice"),
        selected_mic_id="m0",
        selected_voice="local-voice",
    )
    assert ctrl._mic_combo.count() == 2
    assert ctrl._voice_combo.count() == 2

    ctrl._on_ptt_pressed()
    assert ctrl.is_recording is True
    assert "Recording" in ctrl.status_text

    ctrl._on_ptt_released()
    assert ctrl.is_recording is False
    assert ptt_events == ["press", "release"]

    ctrl._on_interrupt_clicked()
    assert interrupted == [True]
    assert ctrl.status_text == "Interrupted"

    ctrl._on_wake_word_toggled(True)
    assert wake_states == [True]

    snap = VoiceSessionSnapshot(
        state=VoiceActivityState.IDLE,
        selected_microphone_id="m1",
        available_microphones=(
            AudioInputDevice(device_id="m0", name="Mic Zero"),
            AudioInputDevice(device_id="m1", name="Mic One"),
        ),
        tts_voice="local-voice",
        available_voices=("default", "local-voice"),
        wake_word_enabled=False,
    )
    ctrl.apply_session_snapshot(snap)
    assert ctrl._mic_combo.currentData() == "m1"
    assert ctrl._voice_combo.currentData() == "local-voice"


def test_main_window_has_voice_controls_wired() -> None:
    _ensure_qapp()

    class _DummyBridge:
        is_running = False
        application = SimpleNamespace()

    win = MainWindow(_DummyBridge(), enable_tray=False)  # type: ignore[arg-type]
    assert isinstance(win.chat_workspace.voice_controls, VoiceControlsWidget)
    win.close()
