"""Section 1.2 stabilization regression tests for startup, bridge sync, and draining."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QApplication

from aura.core.application import Application
from aura.core.config import Settings
from aura.core.lifecycle import LifecycleState
from aura.ui.bridge import AsyncBackendBridge


@pytest.fixture
def qt_app() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def _make_app(tmp_path: Path) -> Application:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        proactive_start_background_loop=False,
    )
    return Application(settings, logging.getLogger("test.aura.s12"))


def test_bridge_stop_drains_task_manager_worker_before_db_shutdown(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    bridge = AsyncBackendBridge(app)
    bridge.start()

    worker_outcome: list[str] = []
    started = threading.Event()

    async def _submit_backend_worker() -> None:
        async def _worker(_ctx=None) -> str:
            started.set()
            await asyncio.sleep(0.15)
            conv = await app.conversation_engine.create_conversation(title="Drained On Stop")
            worker_outcome.append(f"saved:{conv.conversation_id}")
            return "ok"

        await app.task_manager.submit_task("s12-drain-worker", _worker)

    assert bridge.loop is not None
    asyncio.run_coroutine_threadsafe(_submit_backend_worker(), bridge.loop).result(timeout=5.0)
    assert started.wait(timeout=2.0)

    stopped = bridge.stop(timeout_seconds=10.0)
    assert stopped is True
    assert bridge.is_thread_alive is False
    assert app.state is LifecycleState.STOPPED
    assert len(worker_outcome) == 1
    assert worker_outcome[0].startswith("saved:")


def test_bridge_stop_cancels_long_running_ui_task_without_hanging(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    app = _make_app(tmp_path)
    bridge = AsyncBackendBridge(app)
    bridge.start()

    started = threading.Event()

    async def _long_ui_task(_emit) -> str:
        started.set()
        await asyncio.sleep(30.0)
        return "never"

    bridge.submit(_long_ui_task)
    assert started.wait(timeout=2.0)

    t0 = time.monotonic()
    stopped = bridge.stop(timeout_seconds=5.0)
    elapsed = time.monotonic() - t0

    assert stopped is True
    assert elapsed < 3.0
    assert bridge.is_thread_alive is False
    assert app.state is LifecycleState.STOPPED


def test_bridge_immediate_start_then_stop_is_race_free(
    qt_app: QApplication,
    tmp_path: Path,
) -> None:
    for idx in range(5):
        app = _make_app(tmp_path / f"cycle_{idx}")
        bridge = AsyncBackendBridge(app)
        bridge.start(timeout_seconds=10.0)
        assert bridge.loop is not None
        assert bridge.loop.is_running() is True
        assert bridge.stop(timeout_seconds=5.0) is True
        assert bridge.is_thread_alive is False
        assert app.state is LifecycleState.STOPPED


def test_bridge_start_failure_releases_managed_ollama_and_episodic_store(
    qt_app: QApplication,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _make_app(tmp_path)
    fake_ollama = MagicMock()
    fake_episodic = MagicMock()
    app._managed_ollama = fake_ollama  # type: ignore[attr-defined]
    app._episodic_store = fake_episodic  # type: ignore[attr-defined]

    async def _failing_start() -> None:
        raise RuntimeError("simulated startup crash")

    monkeypatch.setattr(app, "start", _failing_start)

    bridge = AsyncBackendBridge(app)
    with pytest.raises(RuntimeError, match="simulated startup crash"):
        bridge.start(timeout_seconds=5.0)

    assert bridge.is_running is False
    assert bridge.is_thread_alive is False
    fake_ollama.stop_if_owned.assert_called_once()
    fake_episodic.close.assert_called_once()
