"""Unit tests for DesktopVoiceBackend fallback, barge-in, and MainWindow TTS routing."""

from __future__ import annotations

import os
import sys
import types
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from PySide6.QtWidgets import QApplication

from aura.ui.main_window import MainWindow
from aura.voice.desktop_backend import DesktopVoiceBackend


def _get_qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_desktop_voice_backend_offline_fallback_on_edge_tts_failure() -> None:
    spoken_texts: list[str] = []

    class _FakeEngine:
        def say(self, text: str) -> None:
            spoken_texts.append(text)

        def runAndWait(self) -> None:
            return None

        def stop(self) -> None:
            return None

    fake_pyttsx3 = types.ModuleType("pyttsx3")
    fake_pyttsx3.init = lambda: _FakeEngine()

    backend = DesktopVoiceBackend(default_voice="en-US-AriaNeural")
    with (
        patch.object(backend, "_synth_edge_tts", side_effect=RuntimeError("network offline")),
        patch.dict(sys.modules, {"pyttsx3": fake_pyttsx3}),
    ):
        backend.speak("Offline fallback check")
        assert backend._speech_thread is not None
        backend._speech_thread.join(timeout=3.0)

    assert spoken_texts == ["Offline fallback check"]


def test_desktop_voice_backend_barge_in_interrupts_active_playback() -> None:
    backend = DesktopVoiceBackend()
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None

    with backend._lock:
        backend._active_proc = fake_proc

    backend.interrupt_speech()

    assert backend._stop_event.is_set()
    fake_proc.terminate.assert_called_once()


def test_mainwindow_assistant_reply_speaks_only_when_tts_enabled() -> None:
    _get_qapp()
    spoken: list[str] = []

    class _SpyBackend:
        def start_listening(self) -> None:
            return None

        def stop_listening(self) -> None:
            return None

        def speak(self, text: str) -> None:
            spoken.append(text)

    window = MainWindow.__new__(MainWindow)
    vc = SimpleNamespace(
        _tts_enabled=False,
        is_available=True,
        speak_if_enabled=lambda text: spoken.append(text) if vc._tts_enabled else False,
        set_backend=lambda b: None,
    )
    window._chat_workspace = SimpleNamespace(voice_controls=vc)

    window.on_assistant_reply("First reply while muted")
    assert spoken == []

    vc._tts_enabled = True
    window.on_assistant_reply("Second reply with TTS active")
    assert spoken == ["Second reply with TTS active"]
