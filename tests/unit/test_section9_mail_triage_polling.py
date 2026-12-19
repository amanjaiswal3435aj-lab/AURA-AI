"""Unit tests for overlap-guarded IMAP unread mail triage QTimer polling in MainWindow."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from aura.core.bootstrap import bootstrap_mainwindow_section8
from aura.core.config import Settings
from aura.integrations.calendar_email import InboxMessage
from aura.ui.main_window import MainWindow


class _SignalRelay(QObject):
    succeeded = Signal(object)
    failed = Signal(str)
    finished = Signal()


class _ControlledAsyncBridge:
    """Minimal Qt-safe background asyncio loop for deterministic QTimer tests."""

    def __init__(self, settings: Settings) -> None:
        self.application = SimpleNamespace(settings=settings)
        self.is_running = True
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_forever()
        finally:
            # Flush queued call_soon_threadsafe callbacks so pending tasks register first.
            self._loop.run_until_complete(asyncio.sleep(0))
            pending = asyncio.all_tasks(self._loop)
            for task in pending:
                task.cancel()
            if pending:
                self._loop.run_until_complete(
                    asyncio.gather(*pending, return_exceptions=True)
                )
            self._loop.run_until_complete(self._loop.shutdown_asyncgens())
            self._loop.close()

    def submit(
        self,
        coro: Coroutine[Any, Any, Any],
        *,
        on_succeeded: Callable[[Any], None] | None = None,
        on_failed: Callable[[str], None] | None = None,
        on_finished: Callable[[], None] | None = None,
    ) -> Any:
        relay = _SignalRelay()
        if on_succeeded is not None:
            relay.succeeded.connect(on_succeeded)
        if on_failed is not None:
            relay.failed.connect(on_failed)
        if on_finished is not None:
            relay.finished.connect(on_finished)

        future = asyncio.run_coroutine_threadsafe(coro, self._loop)

        def _done_cb(done_future: Any) -> None:
            try:
                if done_future.cancelled():
                    return
                exc = done_future.exception()
                if exc is not None:
                    relay.failed.emit(str(exc))
                else:
                    relay.succeeded.emit(done_future.result())
            finally:
                relay.finished.emit()

        def _cancel() -> bool:
            return future.cancel()

        future.add_done_callback(_done_cb)
        return SimpleNamespace(
            is_done=False,
            cancel=_cancel,
        )

    def stop(self) -> None:
        self.is_running = False
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=2.0)


def _pump_until(app: QApplication, predicate: Callable[[], bool], timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return predicate()


def test_mainwindow_mail_triage_qtimer_overlap_guard_dedup_and_urgent_tray_alerts(
    tmp_path: Path,
) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)  # type: ignore[call-arg]
    bridge = _ControlledAsyncBridge(settings)
    win = MainWindow(bridge)  # type: ignore[arg-type]
    alerts: list[tuple[str, str]] = []
    win.set_section8_alert_sink(lambda title, msg: alerts.append((title, msg)))

    gate = threading.Event()
    fetch_calls: list[int] = []
    batches: list[list[InboxMessage]] = [
        [
            InboxMessage(
                message_id="101",
                sender="mentor@example.com",
                subject="Weekly newsletter",
                body="FYI notes for next month.",
            ),
            InboxMessage(
                message_id="102",
                sender="ops@example.com",
                subject="URGENT: Production deadline today",
                body="Please review before 5 PM.",
            ),
        ],
        [
            # 102 remains unread in inbox (should be deduplicated), 103 is normal only
            InboxMessage(
                message_id="102",
                sender="ops@example.com",
                subject="URGENT: Production deadline today",
                body="Please review before 5 PM.",
            ),
            InboxMessage(
                message_id="103",
                sender="team@example.com",
                subject="Coffee chat",
                body="Whenever you are free.",
            ),
        ],
    ]

    class _FakeMailClient:
        async def fetch_unread_messages(self, *, limit: int = 10) -> list[InboxMessage]:
            fetch_calls.append(limit)
            if len(fetch_calls) == 1:
                await asyncio.to_thread(gate.wait, 2.0)
            idx = min(len(fetch_calls) - 1, len(batches) - 1)
            return list(batches[idx])

    try:
        win.attach_section8_ecosystem(mail_client=_FakeMailClient())  # type: ignore[arg-type]
        assert win.is_mail_triage_polling_active is False

        win.start_mail_triage_polling(25, limit=7)
        assert win.is_mail_triage_polling_active is True
        assert win.mail_triage_timer.interval() == 25

        # Wait until first tick dispatches fetch #1 and blocks on `gate`
        assert _pump_until(app, lambda: len(fetch_calls) == 1)
        assert fetch_calls == [7]

        # While fetch #1 is in flight, additional timer ticks / manual checks are skipped
        time.sleep(0.06)
        app.processEvents()
        assert win.trigger_mail_triage_check() is False
        assert len(fetch_calls) == 1

        # Release fetch #1 -> emits exactly one urgent tray alert for message 102
        gate.set()
        assert _pump_until(app, lambda: len(alerts) == 1)
        assert alerts[0][0] == "AURA Urgent Mail"
        assert "ops@example.com" in alerts[0][1]
        assert "URGENT: Production deadline today" in alerts[0][1]

        # Wait for fetch #2 -> message 102 is deduplicated and 103 is normal (no new alert)
        assert _pump_until(app, lambda: len(fetch_calls) >= 2)
        time.sleep(0.04)
        app.processEvents()
        assert len(alerts) == 1
    finally:
        win.close()
        assert win.is_mail_triage_polling_active is False
        bridge.stop()


def test_bootstrap_starts_mail_triage_polling_when_configured(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication([])
    assert app is not None

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        environment="development",
        data_dir=tmp_path,
        mail_imap_host="imap.example.com",
        mail_smtp_host="smtp.example.com",
        mail_username="aman@example.com",
        mail_password="app-password",
        mail_poll_interval_seconds=20.0,
        mail_triage_fetch_limit=15,
    )
    dummy_bridge = SimpleNamespace(application=SimpleNamespace(settings=settings), is_running=False)
    win = MainWindow(dummy_bridge)  # type: ignore[arg-type]
    try:
        bundle = bootstrap_mainwindow_section8(win, settings)
        assert bundle.mail_client is not None
        assert win.is_mail_triage_polling_active is True
        assert win.mail_triage_timer.interval() == 20_000
        assert win._mail_triage_fetch_limit == 15
    finally:
        win.close()
        assert win.is_mail_triage_polling_active is False
