"""Unit tests for MainWindow active-target formatting and one-click reset."""

from __future__ import annotations

from dataclasses import dataclass

from aura.ui import main_window as mw_mod


@dataclass
class _FakeSession:
    active_hwnd: int | None = 98765
    last_search_query: str | None = "aura ai"
    active_project_path: str | None = "D:/AURA AI"
    reset_calls: int = 0

    def clear_active_target(self) -> None:
        self.reset_calls += 1
        self.active_hwnd = None
        self.last_search_query = None
        self.active_project_path = None


class _FakeLabel:
    def __init__(self) -> None:
        self.text = ""

    def setText(self, value: str) -> None:
        self.text = value


def test_format_and_reset_active_target() -> None:
    session = _FakeSession()
    summary = mw_mod.format_active_session_target(session)
    assert "Chrome #98765" in summary
    assert "aura ai" in summary
    assert "D:/AURA AI" in summary

    mw_mod.reset_active_session_target(session)
    assert session.reset_calls == 1
    assert mw_mod.format_active_session_target(session) == "Target: none"


def test_mainwindow_refresh_and_reset_hooks() -> None:
    window = mw_mod.MainWindow.__new__(mw_mod.MainWindow)
    window.session_context = _FakeSession(active_project_path="D:/cloudlens-ai")
    window.active_target_label = _FakeLabel()

    window.refresh_active_target_indicator()
    assert "D:/cloudlens-ai" in window.active_target_label.text

    window.on_reset_active_target_clicked()
    assert window.active_target_label.text == "Target: none"


def test_on_engine_run_completed_refreshes_target() -> None:
    window = mw_mod.MainWindow.__new__(mw_mod.MainWindow)
    window.session_context = _FakeSession(last_search_query="cloudlens audit")
    window.active_target_label = _FakeLabel()

    window.on_engine_run_completed()
    assert "cloudlens audit" in window.active_target_label.text

class _FakeSignal:
    def __init__(self) -> None:
        self.callbacks: list[object] = []

    def connect(self, cb: object) -> None:
        self.callbacks.append(cb)

    def emit(self, *args: object) -> None:
        for cb in list(self.callbacks):
            cb(*args)


class _FakeWorker:
    def __init__(self) -> None:
        self.finished = _FakeSignal()
        self.turn_completed = _FakeSignal()
        self.completed = _FakeSignal()


def test_bind_engine_signals_connects_completion_hooks() -> None:
    window = mw_mod.MainWindow.__new__(mw_mod.MainWindow)
    window.session_context = _FakeSession(last_search_query="signal sync")
    window.active_target_label = _FakeLabel()
    worker = _FakeWorker()

    window.bind_engine_signals(worker)
    worker.finished.emit()
    assert "signal sync" in window.active_target_label.text

    window.session_context = _FakeSession(last_search_query="turn sync")
    worker.turn_completed.emit({"ok": True})
    assert "turn sync" in window.active_target_label.text

def test_bind_engine_signals_skips_duplicate_worker_binding() -> None:
    class _CountingSignal:
        def __init__(self) -> None:
            self.connect_calls = 0
            self.callbacks: list[object] = []

        def connect(self, cb: object) -> None:
            self.connect_calls += 1
            self.callbacks.append(cb)

        def emit(self, *args: object) -> None:
            for cb in list(self.callbacks):
                cb(*args)

    class _CountingWorker:
        def __init__(self) -> None:
            self.finished = _CountingSignal()
            self.turn_completed = _CountingSignal()
            self.completed = _CountingSignal()

    window = mw_mod.MainWindow.__new__(mw_mod.MainWindow)
    window.session_context = _FakeSession(last_search_query="once only")
    window.active_target_label = _FakeLabel()
    worker = _CountingWorker()

    window.bind_engine_signals(worker)
    window.bind_engine_signals(worker)
    assert worker.finished.connect_calls == 1
    assert worker.turn_completed.connect_calls == 1
    assert worker.completed.connect_calls == 1

    window.bind_engine_signals(worker, force=True)
    assert worker.finished.connect_calls == 2

def test_mainwindow_offscreen_reset_button_click_updates_target_label(
    monkeypatch,
) -> None:
    from types import SimpleNamespace

    from PySide6.QtWidgets import QApplication, QLabel, QMainWindow, QPushButton, QStatusBar

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])

    window = mw_mod.MainWindow.__new__(mw_mod.MainWindow)
    QMainWindow.__init__(window)
    window.session_context = None
    window._active_task_handle = None
    window.active_target_label = QLabel("Target: none")
    window.reset_target_button = QPushButton("Reset Target")

    status_bar = QStatusBar()
    status_bar.addWidget(window.active_target_label)
    status_bar.addPermanentWidget(window.reset_target_button)
    window.setStatusBar(status_bar)
    window.reset_target_button.clicked.connect(
        lambda: window.on_reset_active_target_clicked()
    )

    ctx = SimpleNamespace(
        active_hwnd=98765,
        active_browser_hwnd=98765,
        active_browser_app="chrome.exe",
        active_project_path="D:/demo",
        last_search_query="aura ai",
    )
    ctx.clear_active_target = lambda: (
        setattr(ctx, "active_hwnd", None),
        setattr(ctx, "active_browser_hwnd", None),
        setattr(ctx, "active_browser_app", None),
        setattr(ctx, "active_project_path", None),
        setattr(ctx, "last_search_query", None),
    )

    try:
        window.bind_session_context(ctx)
        before = window.active_target_label.text()
        assert "aura ai" in before

        window.reset_target_button.click()
        app.processEvents()

        after = window.active_target_label.text()
        assert after != before
        assert "Target: none" in after
    finally:
        window.deleteLater()


def test_mainwindow_declares_required_qt_signals() -> None:
    """Guard against accidental removal of MainWindow Qt Signal declarations."""
    from PySide6.QtCore import Signal

    required_signals = (
        "_connectivity_probed",
        "_mode_filter_requested",
        "_status_message_requested",
        "login_authenticated",
        "agent_progress_received",
        "agent_run_finished",
        "conversation_updated",
        "notification_requested",
        "quit_requested",
    )
    missing = [
        name
        for name in required_signals
        if not isinstance(getattr(mw_mod.MainWindow, name, None), Signal)
    ]
    assert not missing, f"MainWindow missing Qt Signal declarations: {missing}"


def test_on_reset_active_target_clicked_clears_bound_engines_flag(monkeypatch) -> None:
    """Verify clear_bound_engines=True clears bound engine IDs while default preserves them."""
    from types import SimpleNamespace

    from PySide6.QtWidgets import QApplication, QLabel, QMainWindow

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    _ = QApplication.instance() or QApplication([])

    window = mw_mod.MainWindow.__new__(mw_mod.MainWindow)
    QMainWindow.__init__(window)
    window.session_context = None
    window._active_task_handle = None
    window.active_target_label = QLabel("Target: none")
    window._bound_engine_signal_ids = {101, 202}

    ctx = SimpleNamespace(
        active_hwnd=42,
        active_browser_hwnd=42,
        active_browser_app="chrome.exe",
        active_project_path="D:/demo",
        last_search_query="aura",
    )
    ctx.clear_active_target = lambda: (
        setattr(ctx, "active_hwnd", None),
        setattr(ctx, "active_browser_hwnd", None),
        setattr(ctx, "active_browser_app", None),
        setattr(ctx, "active_project_path", None),
        setattr(ctx, "last_search_query", None),
    )

    try:
        window.bind_session_context(ctx)

        # Default behavior preserves bound engine signal IDs
        window.on_reset_active_target_clicked()
        assert window._bound_engine_signal_ids == {101, 202}
        assert "Target: none" in window.active_target_label.text()

        # Explicit clear_bound_engines=True resets bound engine tracking
        window.on_reset_active_target_clicked(clear_bound_engines=True)
        assert window._bound_engine_signal_ids == set()
    finally:
        window.deleteLater()
