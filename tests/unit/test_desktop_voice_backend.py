"""Unit tests for DesktopVoiceBackend Hybrid TTS routing, barge-in, and MainWindow TTS gating."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import MagicMock

from PySide6.QtWidgets import QApplication

from aura.ui.main_window import MainWindow
from aura.voice.desktop_backend import DesktopVoiceBackend
from aura.voice.edge_tts_provider import DEFAULT_EDGE_VOICE
from aura.voice.hybrid_tts import HybridTtsProvider


class _StubTts:
    def __init__(self, label: str, fail: bool = False) -> None:
        self.label = label
        self.fail = fail
        self.spoken: list[str] = []
        self.voices_used: list[str] = []
        self.stop_calls = 0

    def list_voices(self) -> list[str]:
        return [f"{self.label}-default"]

    async def speak(
        self,
        text: str,
        *,
        voice: str = "default",
        rate: int = 175,
        volume: float = 1.0,
    ) -> None:
        if self.fail:
            raise RuntimeError("network offline")
        self.spoken.append(text)
        self.voices_used.append(voice)

    def stop_speaking(self) -> None:
        self.stop_calls += 1


def _get_qapp() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return app


def test_desktop_voice_backend_offline_fallback_on_online_failure() -> None:
    offline = _StubTts("offline")
    online = _StubTts("online", fail=True)
    hybrid = HybridTtsProvider(
        offline_provider=offline,
        online_provider=online,
        connectivity_probe=lambda: True,
    )

    backend = DesktopVoiceBackend(tts_provider=hybrid)
    assert backend._voice == DEFAULT_EDGE_VOICE

    backend.speak("**Offline** fallback check 4 GB")
    assert backend._speech_thread is not None
    backend._speech_thread.join(timeout=3.0)

    assert backend.last_decision is not None
    assert backend.last_decision.backend == "offline"
    assert backend.last_decision.reason == "online_failed_fallback"
    assert offline.spoken == ["Offline fallback check 4 gigabytes"]


def test_desktop_voice_backend_privacy_gate_and_supertonic_voice_guard() -> None:
    offline = _StubTts("offline")
    online = _StubTts("online")
    hybrid = HybridTtsProvider(
        offline_provider=offline,
        online_provider=online,
        connectivity_probe=lambda: True,
    )

    backend = DesktopVoiceBackend(tts_provider=hybrid)
    backend.set_voice("M1")
    backend.speak("Private check", is_private=True)
    assert backend._speech_thread is not None
    backend._speech_thread.join(timeout=3.0)

    assert backend.last_decision is not None
    assert backend.last_decision.backend == "offline"
    assert backend.last_decision.reason == "privacy_gate"
    assert offline.voices_used == ["M1"]

    backend.speak("Public check", is_private=False)
    assert backend._speech_thread is not None
    backend._speech_thread.join(timeout=3.0)

    assert backend.last_decision.backend == "online"
    assert online.voices_used == [DEFAULT_EDGE_VOICE]


def test_desktop_voice_backend_barge_in_interrupts_active_playback() -> None:
    stub = _StubTts("tts")
    backend = DesktopVoiceBackend(tts_provider=stub)
    fake_proc = MagicMock()
    fake_proc.poll.return_value = None

    with backend._lock:
        backend._active_proc = fake_proc

    backend.interrupt_speech()

    assert backend._stop_event.is_set()
    assert stub.stop_calls == 1
    fake_proc.terminate.assert_called_once()


def test_mainwindow_assistant_reply_speaks_only_when_tts_enabled() -> None:
    _get_qapp()
    spoken: list[str] = []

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
