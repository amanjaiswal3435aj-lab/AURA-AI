"""Unit tests for Section 9 MainWindow QTimer polling, overlap guards, and tray alerts."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import Callable, Coroutine
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PySide6.QtWidgets import QApplication

from aura.integrations.messaging_bridge import (
    MessagingPlatform,
    RemoteMessagingBridge,
    TelegramBotTransport,
)
from aura.integrations.notes_sync import NotesKnowledgeSyncConnector
from aura.ui.main_window import MainWindow


class _ControlledAsyncBridge:
    """Test bridge that runs coroutines on a background event loop and marshals callbacks."""

    def __init__(self) -> None:
        self.application = SimpleNamespace(settings=SimpleNamespace(environment="testing"))
        self.is_running = True
        self.submitted_count = 0
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._pending_callbacks: list[Callable[[], None]] = []
        self._lock = threading.Lock()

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
    ) -> SimpleNamespace:
        self.submitted_count += 1
        state = {"done": False}
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)

        def _done_cb(fut: Any) -> None:
            state["done"] = True
            try:
                res = fut.result()
                if on_succeeded is not None:
                    self._enqueue(lambda: on_succeeded(res))
            except Exception as exc:
                if on_failed is not None:
                    msg = str(exc)
                    self._enqueue(lambda: on_failed(msg))
            finally:
                if on_finished is not None:
                    self._enqueue(on_finished)

        def _cancel() -> bool:
            return future.cancel()

        future.add_done_callback(_done_cb)
        return SimpleNamespace(
            is_done=False,
            cancel=_cancel,
        )

    def _enqueue(self, fn: Callable[[], None]) -> None:
        with self._lock:
            self._pending_callbacks.append(fn)

    def drain_callbacks(self) -> None:
        while True:
            with self._lock:
                batch = list(self._pending_callbacks)
                self._pending_callbacks.clear()
            if not batch:
                return
            for fn in batch:
                fn()

    def shutdown(self) -> None:
        self.is_running = False
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(timeout=2.0)
        self._loop.close()


def _wait_until(
    app: QApplication,
    bridge: _ControlledAsyncBridge,
    predicate: Callable[[], bool],
    timeout_s: float = 3.0,
) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        app.processEvents()
        bridge.drain_callbacks()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for background polling condition.")


def test_mainwindow_telegram_and_vault_qtimer_polling_with_overlap_guard_and_tray_alerts(
    tmp_path: Path,
) -> None:
    app = QApplication.instance() or QApplication([])
    assert isinstance(app, QApplication)

    class _TgHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path.endswith("/getUpdates") and body.get("offset") is None:
                payload = {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 200,
                            "message": {
                                "from": {"id": 42},
                                "chat": {"id": 42},
                                "text": "/sync",
                            },
                        }
                    ],
                }
            else:
                payload = {"ok": True, "result": []}
            encoded = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    tg_server = ThreadingHTTPServer(("127.0.0.1", 0), _TgHandler)
    tg_thread = threading.Thread(target=tg_server.serve_forever, daemon=True)
    tg_thread.start()

    bridge = _ControlledAsyncBridge()
    win = MainWindow(bridge)  # type: ignore[arg-type]
    alerts: list[tuple[str, str]] = []

    try:
        win.set_section8_alert_sink(lambda title, msg: alerts.append((title, msg)))

        vault_dir = tmp_path / "obsidian_notes"
        notes_conn = NotesKnowledgeSyncConnector()
        notes_conn.push_note("roadmap", "Section 9 Roadmap", "- [ ] Wire QTimer polling\n")

        msg_bridge = RemoteMessagingBridge(command_handler=lambda m: f"ACK:{m.text}")
        msg_bridge.allow_sender(MessagingPlatform.TELEGRAM, "42")
        tg_transport = TelegramBotTransport(
            "token-sec9",
            api_base=f"http://127.0.0.1:{tg_server.server_address[1]}",
        )

        win.attach_section8_ecosystem(
            messaging_bridge=msg_bridge,
            notes_connector=notes_conn,
            notes_vault_dir=vault_dir,
            telegram_transport=tg_transport,
        )

        # Verify overlap guard prevents duplicate scheduling while in flight
        assert win.trigger_telegram_poll_check() is True
        assert win.trigger_telegram_poll_check() is False
        _wait_until(app, bridge, lambda: not win._telegram_poll_in_flight)
        assert any(title == "AURA Telegram" and "ACK:/sync" in msg for title, msg in alerts)

        # Verify vault sync overlap guard and tray alert
        assert win.trigger_vault_sync_check() is True
        assert win.trigger_vault_sync_check() is False
        _wait_until(app, bridge, lambda: not win._vault_sync_in_flight)
        assert (vault_dir / "roadmap.md").is_file()
        assert any(title == "AURA Notes Sync" and "1 note(s)" in msg for title, msg in alerts)

        # Verify QTimer start/stop lifecycle
        win.start_telegram_polling(interval_ms=25)
        win.start_vault_sync_polling(interval_ms=25)
        assert win.is_telegram_polling_active is True
        assert win.is_vault_sync_polling_active is True

        before_submits = bridge.submitted_count
        _wait_until(app, bridge, lambda: bridge.submitted_count > before_submits)

        win.stop_telegram_polling()
        win.stop_vault_sync_polling()
        assert win.is_telegram_polling_active is False
        assert win.is_vault_sync_polling_active is False
    finally:
        win.close()
        bridge.shutdown()
        tg_server.shutdown()
        tg_server.server_close()
