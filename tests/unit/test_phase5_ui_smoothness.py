"""Regression tests for Phase 5 UI smoothness: coalesced streaming and idle timer gating."""

from __future__ import annotations

import os
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMainWindow

from aura.ui.main_window import MainWindow
from aura.ui.widgets.chat_workspace import ChatWorkspace
from aura.ui.widgets.message_widgets import RichTranscriptView


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_phase5_rich_transcript_coalesces_tokens_at_33ms_and_keeps_plain_text_live(
    qt_app: QApplication,
) -> None:
    view = RichTranscriptView()
    assert view._stream_flush_timer.interval() == 33

    view.begin_stream("AURA")
    bubble = view.message_bubbles[-1]
    paint_calls: list[str] = []
    orig_set_streaming = bubble.set_streaming_text

    def _spy(text: str) -> None:
        paint_calls.append(text)
        orig_set_streaming(text)

    bubble.set_streaming_text = _spy  # type: ignore[method-assign]

    started = time.perf_counter()
    for i in range(400):
        view.append_stream_delta(f"tok{i} ")
    ingest_ms = (time.perf_counter() - started) * 1000.0

    # Zero immediate synchronous paints during burst; plain_text() still sees all 400 tokens.
    assert len(paint_calls) == 0
    assert ingest_ms < 250.0
    assert "tok0 " in view.plain_text()
    assert "tok399 " in view.plain_text()

    # Single coalesced flush renders the full buffered text in one widget update.
    view._flush_stream_render()
    assert len(paint_calls) == 1
    assert "tok399 " in paint_calls[0]

    view.finish_stream()
    assert "tok399 " in view.plain_text()


def test_phase5_rich_transcript_respects_user_scroll_up_during_streaming(
    qt_app: QApplication,
) -> None:
    view = RichTranscriptView()
    view.resize(480, 180)
    view.set_entries([("You", f"Prompt {i}\n" + ("line\n" * 6)) for i in range(8)])
    qt_app.processEvents()

    bar = view.verticalScrollBar()
    assert bar is not None
    bar.setRange(0, 500)
    bar.setValue(40)

    view._scroll_pending = False
    view._scroll_to_bottom(force=False)
    assert view._scroll_pending is False
    assert bar.value() == 40

    view._scroll_to_bottom(force=True)
    assert view._scroll_pending is True
    qt_app.processEvents()
    assert view._scroll_pending is False
    assert bar.value() == bar.maximum()


def test_phase5_chat_workspace_buffers_stream_tokens_and_updates_branch_on_finish(
    qt_app: QApplication,
) -> None:
    workspace = ChatWorkspace()
    workspace.append_message("You", "Stream test")
    workspace.begin_assistant_stream("AURA")

    for chunk in ("Alpha ", "Beta ", "Gamma"):
        workspace.append_stream_delta(chunk)

    assert "Alpha Beta Gamma" in workspace.transcript_plain_text()
    workspace.finish_assistant_stream()
    assert "Alpha Beta Gamma" in workspace.transcript_plain_text()
    assert workspace.branch_tree.active_entries()[-1] == ("AURA", "Alpha Beta Gamma")


def test_phase5_mainwindow_pauses_background_timers_when_hidden_and_resumes_on_show(
    qt_app: QApplication,
) -> None:
    win = MainWindow.__new__(MainWindow)
    QMainWindow.__init__(win)
    win._bridge = SimpleNamespace(
        application=SimpleNamespace(settings=SimpleNamespace(environment="production"))
    )
    win._connectivity_mode = "auto"

    win._studio_telemetry_timer = QTimer(win)
    win._studio_telemetry_timer.setInterval(5000)
    win._studio_telemetry_timer.start()

    win._connectivity_timer = QTimer(win)
    win._connectivity_timer.setInterval(8000)
    win._connectivity_timer.start()

    assert win._studio_telemetry_timer.isActive() is True
    assert win._connectivity_timer.isActive() is True

    win._set_background_ui_timers_paused(True)
    assert win._studio_telemetry_timer.isActive() is False
    assert win._connectivity_timer.isActive() is False

    win._set_background_ui_timers_paused(False)
    assert win._studio_telemetry_timer.isActive() is True
    assert win._connectivity_timer.isActive() is True

    win._studio_telemetry_timer.stop()
    win._connectivity_timer.stop()
