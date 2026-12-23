"""Unit tests wiring WebPageWatcherService into MainWindow and AuraSystemTrayController."""

from __future__ import annotations

import logging
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.browser import BrowserConfig, WatchKind, WebPageWatcherService
from aura.core.application import Application
from aura.core.config import Settings
from aura.ui import AsyncBackendBridge, MainWindow

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _qapp() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


def _pump_until(app: QApplication, predicate, timeout_seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return bool(predicate())


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@pytest.mark.asyncio
async def test_mainwindow_watcher_timer_alerts_cooldown_and_overlap_guard(
    tmp_path: Path,
) -> None:
    qt_app = _qapp()
    approved = tmp_path / "workspace"
    approved.mkdir()
    clock = _Clock(datetime(2026, 12, 15, 16, 0, 0, tzinfo=UTC))
    feed_url = "https://feeds.example.org/releases.xml"

    versions = [
        (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<rss version='2.0'><channel><title>Releases</title>"
            "<item><guid>v1</guid><title>v1.0.0</title>"
            "<description>Baseline release.</description></item>"
            "</channel></rss>"
        ),
        (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<rss version='2.0'><channel><title>Releases</title>"
            "<item><guid>v1</guid><title>v1.0.0</title>"
            "<description>Baseline release.</description></item>"
            "<item><guid>v2</guid><title>v1.1.0</title>"
            "<description>Added watcher alerts.</description></item>"
            "</channel></rss>"
        ),
        (
            '<?xml version="1.0" encoding="UTF-8"?>'
            "<rss version='2.0'><channel><title>Releases</title>"
            "<item><guid>v1</guid><title>v1.0.0</title>"
            "<description>Baseline release.</description></item>"
            "<item><guid>v2</guid><title>v1.1.0</title>"
            "<description>Added watcher alerts.</description></item>"
            "<item><guid>v3</guid><title>v1.2.0</title>"
            "<description>Cooldown test entry.</description></item>"
            "</channel></rss>"
        ),
    ]
    idx = 0

    async def _fetcher(url: str) -> tuple[str, str, int | None, str | None]:
        nonlocal idx
        payload = versions[min(idx, len(versions) - 1)]
        idx += 1
        return url, payload, 200, "application/rss+xml"

    bcfg = BrowserConfig(allowed_domains=frozenset({"feeds.example.org"}))
    watcher = WebPageWatcherService(bcfg, tmp_path / "watchers.db", fetcher=_fetcher, clock=clock)
    watcher.add_watch(
        name="AURA Releases",
        url=feed_url,
        kind=WatchKind.RSS,
        check_interval_seconds=30.0,
        alert_cooldown_seconds=300.0,
    )

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path / "aura_data",
        agent_approved_directories=(approved,),
        browser_allowed_domains=frozenset({"feeds.example.org"}),
        web_watcher_poll_interval_seconds=60.0,
    )
    aura_app = Application(settings, logging.getLogger("test.aura.s6.ui.watcher"))
    aura_app._web_page_watcher = watcher
    aura_app._services._registrations.pop(WebPageWatcherService, None)
    aura_app._services.register_instance(WebPageWatcherService, watcher)

    bridge = AsyncBackendBridge(aura_app)
    bridge.start()
    window = MainWindow(
        bridge,
        enable_tray=False,
        health_poll_interval_ms=0,
        enable_health_polling=False,
    )
    alerts_emitted: list[tuple[str, str, bool]] = []
    window.set_web_watcher_alert_sink(
        lambda title, msg, crit: alerts_emitted.append((title, msg, crit))
    )

    try:
        svc_resolved = window._resolve_web_watcher_service()
        print(
            "DIAG:",
            "force_closing=",
            window._force_closing,
            "paused=",
            window._web_watcher_paused,
            "in_flight=",
            window._web_watcher_in_flight,
            "svc=",
            type(svc_resolved),
            "bridge_running=",
            bridge.is_running,
            "thread_alive=",
            bridge.is_thread_alive,
        )
        assert window.trigger_web_watcher_check(force_all=True) is True
        assert _pump_until(qt_app, lambda: len(window._web_watcher_last_results) == 1)
        assert alerts_emitted == []

        window._web_watcher_in_flight = True
        assert window.trigger_web_watcher_check(force_all=True) is False
        window._web_watcher_in_flight = False

        clock.advance(35)
        window.start_web_watcher_polling(50)
        assert window.is_web_watcher_polling_active is True
        assert _pump_until(qt_app, lambda: len(alerts_emitted) == 1)
        window.stop_web_watcher_polling()
        assert window.is_web_watcher_polling_active is False
        assert "1 new" in alerts_emitted[0][1] and "AURA Releases" in alerts_emitted[0][1]

        clock.advance(60)
        assert window.trigger_web_watcher_check(force_all=True) is True
        assert _pump_until(
            qt_app,
            lambda: (
                window._web_watcher_last_results
                and window._web_watcher_last_results[0].alert_suppressed_by_cooldown
            ),
        )
        assert len(alerts_emitted) == 1

        window.system_tray.web_watcher_toggle_action.trigger()
        assert window.is_web_watcher_paused is True
        assert window.system_tray.web_watcher_toggle_action.text() == "Resume Web Watcher"
        assert window.trigger_web_watcher_check(force_all=True) is False

        window.system_tray.web_watcher_toggle_action.trigger()
        assert window.is_web_watcher_paused is False
        assert window.system_tray.web_watcher_toggle_action.text() == "Pause Web Watcher"

        window.start_web_watcher_polling(100)
        window.close()
        assert window.is_web_watcher_polling_active is False
    finally:
        window.close()
        bridge.stop()

def test_bridge_submit_closes_unstarted_direct_coroutine_without_warning(
    tmp_path: Path,
) -> None:
    import gc
    import inspect
    import threading
    import warnings

    qt_app = _qapp()
    approved = tmp_path / "workspace"
    approved.mkdir()
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path / "aura_data",
        agent_approved_directories=(approved,),
    )
    aura_app = Application(settings, logging.getLogger("test.aura.bridge.unstarted"))
    bridge = AsyncBackendBridge(aura_app)
    bridge.start()
    entered = threading.Event()
    gate = threading.Event()
    ran = False

    async def _never_run() -> None:
        nonlocal ran
        ran = True

    coro = _never_run()
    try:
        assert bridge._loop is not None
        bridge._loop.call_soon_threadsafe(lambda: (entered.set(), gate.wait(timeout=1.0)))
        assert entered.wait(timeout=1.0)
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            handle = bridge.submit(coro)
            handle.cancel()
            gate.set()
            assert _pump_until(
                qt_app,
                lambda c=coro: inspect.getcoroutinestate(c) == inspect.CORO_CLOSED,
                timeout_seconds=2.0,
            )
            del coro
            gc.collect()
        unawaited = [
            str(w.message) for w in caught if "was never awaited" in str(w.message)
        ]
        assert ran is False
        assert unawaited == []
    finally:
        gate.set()
        bridge.stop()
