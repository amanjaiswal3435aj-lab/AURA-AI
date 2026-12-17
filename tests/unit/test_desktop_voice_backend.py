"""Unit tests for DesktopVoiceBackend Hybrid TTS routing, native VoiceMode, barge-in, and MainWindow gating."""

from __future__ import annotations

import ast
import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from PySide6.QtWidgets import QApplication

from aura.ui.main_window import MainWindow
from aura.voice.desktop_backend import DesktopVoiceBackend, build_hybrid_tts_provider
from aura.voice.edge_tts_provider import DEFAULT_EDGE_VOICE
from aura.voice.hybrid_tts import HybridTtsProvider
from aura.voice.router import resolve_voice_mode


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


def test_desktop_voice_backend_privacy_gate_and_supertonic_voice_guard(monkeypatch) -> None:
    monkeypatch.setenv("AURA_VOICE_MODE", "offline")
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


def test_native_voice_mode_resolution_skips_probe_and_keeps_privacy_gate(monkeypatch) -> None:
    monkeypatch.delenv("AURA_VOICE_MODE", raising=False)
    assert resolve_voice_mode() == "auto"
    assert resolve_voice_mode("  OFFLINE ") == "offline"
    assert resolve_voice_mode("Online") == "online"
    assert resolve_voice_mode("invalid-mode") == "auto"

    probe_calls = 0

    def _fail_if_probed() -> bool:
        nonlocal probe_calls
        probe_calls += 1
        return True

    # offline mode: native reason, zero probe calls, keeps Supertonic preset on public turns
    offline = _StubTts("offline")
    online = _StubTts("online")
    hybrid_off = HybridTtsProvider(
        offline_provider=offline,
        online_provider=online,
        mode="offline",
        connectivity_probe=_fail_if_probed,
    )
    backend_off = DesktopVoiceBackend(tts_provider=hybrid_off, voice_mode="offline")
    backend_off.set_voice("M1")
    backend_off.speak("Offline public check", is_private=False)
    assert backend_off._speech_thread is not None
    backend_off._speech_thread.join(timeout=3.0)
    assert online.spoken == []
    assert offline.voices_used == ["M1"]
    assert backend_off.last_decision is not None
    assert backend_off.last_decision.backend == "offline"
    assert backend_off.last_decision.reason == "forced_or_no_online_provider"
    assert probe_calls == 0

    # online mode: native reason, zero probe calls, privacy gate & fallback still enforced
    offline2 = _StubTts("offline")
    online2 = _StubTts("online")
    hybrid_on = HybridTtsProvider(
        offline_provider=offline2,
        online_provider=online2,
        mode="online",
        connectivity_probe=_fail_if_probed,
    )
    asyncio.run(hybrid_on.speak("Public check", is_private=False))
    assert hybrid_on.last_decision is not None
    assert hybrid_on.last_decision.backend == "online"
    assert hybrid_on.last_decision.reason == "user_override_online"
    assert probe_calls == 0

    asyncio.run(hybrid_on.speak("Private check", is_private=True))
    assert hybrid_on.last_decision.backend == "offline"
    assert hybrid_on.last_decision.reason == "privacy_gate"

    online2.fail = True
    asyncio.run(hybrid_on.speak("Fallback check", is_private=False))
    assert hybrid_on.last_decision.backend == "offline"
    assert hybrid_on.last_decision.reason == "online_failed_fallback"

    monkeypatch.setenv("AURA_VOICE_MODE", "offline")
    hybrid_env, resolved = build_hybrid_tts_provider(
        offline_provider=_StubTts("off"),
        online_provider=_StubTts("on"),
    )
    assert resolved == "offline"
    assert isinstance(hybrid_env, HybridTtsProvider)
    env_backend = DesktopVoiceBackend()
    assert env_backend.voice_mode == "offline"


def test_application_wires_shared_resolve_voice_mode() -> None:
    app_src = Path("src/aura/core/application.py").read_text(encoding="utf-8")
    tree = ast.parse(app_src)
    top_names = {
        n.name for n in tree.body if isinstance(n, ast.FunctionDef)
    }
    assert "_resolve_voice_mode" not in top_names
    assert "_build_hybrid_tts_from_env" not in top_names
    assert "from aura.voice.router import resolve_voice_mode" in app_src
    assert "mode=resolve_voice_mode()" in app_src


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
