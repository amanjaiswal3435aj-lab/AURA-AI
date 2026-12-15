"""Unit tests for wiring MultimodalUiCoordinator into AuraSystemTrayController and MainWindow."""

from __future__ import annotations

import logging
import os
from pathlib import Path

from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.multimodal.voice_vision import CaptureMode, RegionBox, VoiceTurnState
from aura.ui import AsyncBackendBridge, MainWindow
from aura.ui.widgets.system_tray import AuraSystemTrayController

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _qapp() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


def test_system_tray_exposes_voice_and_screen_actions_and_signals() -> None:
    _qapp()
    tray = AuraSystemTrayController(enable_global_hotkey=False)
    voice_hits: list[str] = []
    screen_hits: list[str] = []
    tray.voice_listen_requested.connect(lambda: voice_hits.append("voice"))
    tray.ask_screen_requested.connect(lambda: screen_hits.append("screen"))

    try:
        menu_texts = [act.text() for act in tray.context_menu.actions() if not act.isSeparator()]
        assert "Voice Mode (Full-Duplex)" in menu_texts
        assert "Ask About My Screen" in menu_texts

        tray.voice_listen_action.trigger()
        tray.ask_screen_action.trigger()

        assert voice_hits == ["voice"]
        assert screen_hits == ["screen"]
    finally:
        tray.cleanup()


def test_main_window_wires_tray_actions_to_multimodal_coordinator(tmp_path: Path) -> None:
    _qapp()
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.aura.ui.multimodal_tray"))
    bridge = AsyncBackendBridge(app)
    bridge.start()
    window = MainWindow(bridge, enable_tray=False)
    dispatched: list[tuple[str, str, tuple[str, ...]]] = []
    window.chat_workspace.send_requested.connect(
        lambda prompt, mode, paths: dispatched.append((prompt, mode, paths))
    )

    try:
        window.system_tray.voice_listen_action.trigger()
        assert (
            window.multimodal_coordinator.snapshot_ui_state().voice_state
            == VoiceTurnState.LISTENING
        )

        snap = window.trigger_ask_about_screen(
            "Explain this stack trace",
            mode=CaptureMode.REGION_SNIP,
            region=RegionBox(left=10, top=20, width=640, height=400),
            window_title="Terminal — api_key=sk-secret999999",
            process_name="WindowsTerminal.exe",
            ocr_text="Failure reported by dev@example.com",
        )
        assert snap.mode == CaptureMode.REGION_SNIP
        assert len(dispatched) == 1
        sent_prompt, _mode, _paths = dispatched[0]
        assert "sk-secret999999" not in sent_prompt
        assert "dev@example.com" not in sent_prompt
        assert "[REDACTED_CRED]" in sent_prompt
        assert "[REDACTED_EMAIL]" in sent_prompt
        assert "Explain this stack trace" in sent_prompt
    finally:
        window.close()
        bridge.stop()
