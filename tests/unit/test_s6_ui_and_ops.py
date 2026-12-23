"""Regression tests for S6: bridge sync, notification honesty, prefs persistence, voice UI."""

import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.tools import (
    SendDesktopNotificationInput,
    SendDesktopNotificationTool,
    Win32DesktopBackend,
)
from aura.ui import AsyncBackendBridge, MainWindow, ThemeMode
from aura.ui.widgets.settings_page import (
    DesktopPreferences,
    load_desktop_preferences,
    save_desktop_preferences,
)
from aura.ui.widgets.voice_controls import VoiceControlsWidget


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def _pump_until(
    qt_app: QApplication,
    predicate: Callable[[], bool],
    *,
    timeout_seconds: float = 5.0,
) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qt_app.processEvents()
    return predicate()


def test_bridge_stop_does_not_clear_thread_or_emit_stopped_when_join_times_out(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.s6.bridge"))
    bridge = AsyncBackendBridge(app)

    stopped_events: list[bool] = []
    errors: list[str] = []
    bridge.stopped.connect(lambda: stopped_events.append(True))
    bridge.backend_error.connect(errors.append)

    # Simulate a thread that blocks past the short join timeout, then exits cleanly.
    release_thread = threading.Event()
    blocker_thread = threading.Thread(
        target=lambda: release_thread.wait(timeout=3.0),
        daemon=True,
    )
    blocker_thread.start()
    bridge._thread = blocker_thread  # type: ignore[attr-defined]
    bridge._running = True  # type: ignore[attr-defined]

    try:
        # 1. Stop with short timeout MUST return False, keep _thread tracked, and NOT emit stopped.
        clean = bridge.stop(timeout_seconds=0.05)
        qt_app.processEvents()
        assert clean is False
        assert bridge.is_thread_alive is True
        assert stopped_events == []
        assert any("did not exit" in msg for msg in errors)

        # New submissions while stopping MUST fail cleanly.
        with pytest.raises(RuntimeError, match="stopping"):
            bridge.submit(lambda _emit: app.shutdown())

        # Restarting while old thread is still alive MUST be refused.
        with pytest.raises(RuntimeError, match="still alive"):
            bridge.start(timeout_seconds=0.2)

        # 2. Once the blocked thread finishes, a follow-up stop() joins cleanly and emits stopped.
        release_thread.set()
        clean2 = bridge.stop(timeout_seconds=2.0)
        qt_app.processEvents()
        assert clean2 is True
        assert bridge.is_thread_alive is False
        assert stopped_events == [True]
    finally:
        release_thread.set()
        blocker_thread.join(timeout=2.0)
        episodic_store = getattr(app, "_episodic_store", None)
        if episodic_store is not None:
            episodic_store.close()


@pytest.mark.asyncio
async def test_notification_without_sink_reports_delivered_false_honestly() -> None:
    # Without a desktop notification sink, Win32DesktopBackend MUST NOT claim delivered=True.
    backend = Win32DesktopBackend(notification_sink=None)
    tool = SendDesktopNotificationTool(backend=backend)
    out = await tool.execute(
        SendDesktopNotificationInput(
            title="Status Update",
            message="No GUI notification sink attached",
            level="info",
        )
    )
    assert out.delivered is False
    assert out.note is not None
    assert "not displayed" in out.note.lower()

    # With an active sink, delivered=True is reported accurately.
    received: list[tuple[str, str, str]] = []
    wired_backend = Win32DesktopBackend(
        notification_sink=lambda title, msg, lvl: received.append((title, msg, lvl))
    )
    wired_tool = SendDesktopNotificationTool(backend=wired_backend)
    out2 = await wired_tool.execute(
        SendDesktopNotificationInput(title="Ready", message="Delivered via sink", level="info")
    )
    assert out2.delivered is True
    assert received == [("Ready", "Delivered via sink", "info")]


def test_desktop_preferences_persist_across_window_restarts(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    prefs_file = tmp_path / "desktop_preferences.json"
    saved = DesktopPreferences(
        theme_mode=ThemeMode.LIGHT,
        default_workspace_mode="agent",
        notifications_enabled=False,
        minimize_to_tray=False,
    )
    save_desktop_preferences(prefs_file, saved)
    loaded = load_desktop_preferences(prefs_file)
    assert loaded == saved

    # Verify corrupt preference file falls back cleanly without crashing.
    bad_file = tmp_path / "corrupt.json"
    bad_file.write_text("{not valid json", encoding="utf-8")
    assert load_desktop_preferences(bad_file) is None

    # End-to-end MainWindow restart persistence test.
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)

    # First session: change preferences and apply -> persisted into data_dir.
    app1 = Application(settings, logging.getLogger("test.aura.s6.prefs1"))
    bridge1 = AsyncBackendBridge(app1)
    bridge1.start()
    win1 = MainWindow(bridge1)
    try:
        h1 = win1.initialize_state()
        assert _pump_until(qt_app, lambda: h1.is_done)
        win1.settings_page._theme_combo.setCurrentIndex(1)  # Light
        win1.settings_page._mode_combo.setCurrentIndex(1)  # Agent
        win1.settings_page._notifications_checkbox.setChecked(False)
        win1.settings_page.apply_preferences()
        assert prefs_file.is_file()
    finally:
        win1.force_quit()
        assert bridge1.stop() is True

    # Second session: new MainWindow loads persisted preferences automatically.
    app2 = Application(settings, logging.getLogger("test.aura.s6.prefs2"))
    bridge2 = AsyncBackendBridge(app2)
    bridge2.start()
    win2 = MainWindow(bridge2)
    try:
        h2 = win2.initialize_state()
        assert _pump_until(qt_app, lambda: h2.is_done)
        assert win2.theme_manager.mode is ThemeMode.LIGHT
        assert win2.chat_workspace.current_mode == "agent"
        assert win2.settings_page.current_preferences().notifications_enabled is False
    finally:
        win2.force_quit()
        assert bridge2.stop() is True


def test_voice_controls_disabled_honestly_without_backend_and_enable_when_attached(
    qt_app: QApplication,
) -> None:
    widget = VoiceControlsWidget(backend=None)
    assert widget.is_available is False
    assert widget._mic_button.isEnabled() is False
    assert widget._tts_button.isEnabled() is False
    assert "disabled" in widget.status_text.lower()
    assert widget.speak_if_enabled("hello") is False

    class _FakeVoiceBackend:
        def __init__(self) -> None:
            self.started = 0
            self.stopped = 0
            self.spoken: list[str] = []

        def start_listening(self) -> None:
            self.started += 1

        def stop_listening(self) -> None:
            self.stopped += 1

        def speak(self, text: str) -> None:
            self.spoken.append(text)

    fake = _FakeVoiceBackend()
    widget.set_backend(fake)
    assert widget.is_available is True
    assert widget._mic_button.isEnabled() is True
    assert widget._tts_button.isEnabled() is True
    widget._tts_button.click()
    assert widget.speak_if_enabled("hello aura") is True
    assert fake.spoken == ["hello aura"]
