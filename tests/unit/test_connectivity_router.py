"""Unit tests for online/offline connectivity probing and fallback policy routing."""

from __future__ import annotations

import socket
from unittest.mock import patch

from aura.ai.connectivity_router import (
    ConnectivityMode,
    RoutingDecision,
    probe_internet,
    resolve_online_offline_route,
)


def test_probe_internet_rejects_loopback_and_malformed_urls() -> None:
    assert probe_internet("http://127.0.0.1:11434") is False
    assert probe_internet("http://localhost:11434") is False
    assert probe_internet("http://[::1]:11434") is False
    assert probe_internet("not-a-valid-url") is False


def test_probe_internet_handles_success_and_oserror() -> None:
    class _DummyConn:
        def __enter__(self) -> object:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

    with patch.object(socket, "create_connection", return_value=_DummyConn()) as mock_conn:
        assert probe_internet("https://api.openai.com/v1/models", timeout_seconds=1.2) is True
        mock_conn.assert_called_once_with(("api.openai.com", 443), timeout=1.2)

    with patch.object(socket, "create_connection", side_effect=OSError("unreachable")):
        assert probe_internet("https://api.openai.com/v1/models", timeout_seconds=1.2) is False


def test_resolve_route_auto_online_enables_cross_provider_ollama_fallback() -> None:
    decision = resolve_online_offline_route(
        mode=ConnectivityMode.AUTO,
        online_provider_id="openai_compatible",
        online_model_id="gpt-4o-mini",
        offline_provider_id="ollama",
        offline_model_id="qwen2.5:7b",
        online_reachable=True,
    )

    assert isinstance(decision, RoutingDecision)
    assert decision.provider_id == "openai_compatible"
    assert decision.model_id == "gpt-4o-mini"
    assert decision.is_online is True
    assert decision.fallback_policy.enabled is True
    assert decision.fallback_policy.allow_cross_provider is True
    assert len(decision.fallback_policy.targets) == 1
    assert decision.fallback_policy.targets[0].provider_id == "ollama"
    assert decision.fallback_policy.targets[0].model_id == "qwen2.5:7b"


def test_resolve_route_auto_offline_switches_directly_to_local_ollama() -> None:
    decision = resolve_online_offline_route(
        mode="auto",
        online_provider_id="openai_compatible",
        online_model_id="gpt-4o-mini",
        offline_provider_id="ollama",
        offline_model_id="qwen2.5:7b",
        online_reachable=False,
    )

    assert decision.provider_id == "ollama"
    assert decision.model_id == "qwen2.5:7b"
    assert decision.is_online is False
    assert decision.fallback_policy.enabled is False
    assert decision.fallback_policy.allow_cross_provider is False
    assert decision.fallback_policy.targets == ()


def test_resolve_route_offline_mode_never_probes_or_uses_online() -> None:
    with patch(
        "aura.ai.connectivity_router.probe_internet",
        side_effect=AssertionError("probe_internet must not run in offline mode"),
    ):
        decision = resolve_online_offline_route(
            mode=ConnectivityMode.OFFLINE,
            online_provider_id="openai_compatible",
            online_model_id="gpt-4o-mini",
            offline_provider_id="ollama",
            offline_model_id="llama3.1:8b",
        )

    assert decision.provider_id == "ollama"
    assert decision.model_id == "llama3.1:8b"
    assert decision.is_online is False
    assert decision.fallback_policy.enabled is False
    assert decision.fallback_policy.allow_cross_provider is False


def test_resolve_route_online_mode_stays_on_online_provider() -> None:
    decision = resolve_online_offline_route(
        mode=ConnectivityMode.ONLINE,
        online_provider_id="openai_compatible",
        online_model_id="gpt-4o-mini",
        offline_provider_id="ollama",
        offline_model_id="qwen2.5:7b",
        online_reachable=True,
    )

    assert decision.provider_id == "openai_compatible"
    assert decision.model_id == "gpt-4o-mini"
    assert decision.is_online is True
    assert decision.fallback_policy.enabled is False
    assert decision.fallback_policy.allow_cross_provider is False


def test_mainwindow_apply_connectivity_route_online_and_offline() -> None:
    import os
    from types import SimpleNamespace

    from PySide6.QtWidgets import QApplication

    from aura.ai.resilience import FallbackPolicy
    from aura.ui.main_window import MainWindow

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])

    selected_calls: list[tuple[str, str]] = []
    models = [
        SimpleNamespace(provider_id="openai_compatible", model_id="gpt-4o-mini"),
        SimpleNamespace(provider_id="ollama", model_id="qwen2.5:7b"),
    ]
    current_selected = [models[0]]

    fake_ai = SimpleNamespace(
        list_models=lambda: models,
        selected_model=lambda: current_selected[0],
        select_model=lambda pid, mid: (
            selected_calls.append((pid, mid)),
            current_selected.__setitem__(
                0,
                SimpleNamespace(provider_id=pid, model_id=mid),
            ),
        )[0],
        _default_fallback_policy=FallbackPolicy(),
    )

    window = MainWindow.__new__(MainWindow)

    with patch("aura.ai.connectivity_router.probe_internet", return_value=True):
        decision_online = window._apply_connectivity_route(fake_ai)

    assert decision_online is not None
    assert decision_online.is_online is True
    assert selected_calls[-1] == ("openai_compatible", "gpt-4o-mini")
    assert fake_ai._default_fallback_policy.enabled is True
    assert fake_ai._default_fallback_policy.allow_cross_provider is True

    with patch("aura.ai.connectivity_router.probe_internet", return_value=False):
        decision_offline = window._apply_connectivity_route(fake_ai)

    assert decision_offline is not None
    assert decision_offline.is_online is False
    assert selected_calls[-1] == ("ollama", "qwen2.5:7b")
    assert fake_ai._default_fallback_policy.enabled is False


def test_mainwindow_routing_mode_label() -> None:
    from types import SimpleNamespace

    from aura.ui.main_window import MainWindow

    window = MainWindow.__new__(MainWindow)
    assert window._routing_mode_label() == ""

    window._last_routing_decision = SimpleNamespace(
        is_online=True,
        provider_id="openai_compatible",
    )
    assert window._routing_mode_label() == " [Online]"

    window._last_routing_decision = SimpleNamespace(
        is_online=False,
        provider_id="ollama",
    )
    assert window._routing_mode_label() == " [Offline / ollama]"


def test_mainwindow_connectivity_mode_selector_updates_routing() -> None:
    import os
    from types import SimpleNamespace

    from PySide6.QtWidgets import QApplication, QComboBox

    from aura.ai.resilience import FallbackPolicy
    from aura.ui.main_window import MainWindow

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])

    models = [
        SimpleNamespace(provider_id="openai_compatible", model_id="gpt-4o-mini"),
        SimpleNamespace(provider_id="ollama", model_id="qwen2.5:7b"),
    ]
    current = [models[0]]
    fake_ai = SimpleNamespace(
        list_models=lambda: models,
        selected_model=lambda: current[0],
        select_model=lambda pid, mid: current.__setitem__(
            0, SimpleNamespace(provider_id=pid, model_id=mid)
        ),
        _default_fallback_policy=FallbackPolicy(),
    )

    from PySide6.QtWidgets import QMainWindow

    window = MainWindow.__new__(MainWindow)
    QMainWindow.__init__(window)
    window._connectivity_mode = "auto"
    combo = window._build_connectivity_mode_selector()
    assert isinstance(combo, QComboBox)
    assert combo.count() == 3

    offline_idx = combo.findData("offline")
    assert offline_idx >= 0
    combo.setCurrentIndex(offline_idx)
    assert window._connectivity_mode == "offline"

    with patch("aura.ai.connectivity_router.probe_internet", return_value=True):
        decision = window._apply_connectivity_route(fake_ai)

    assert decision is not None
    assert decision.provider_id == "ollama"
    assert decision.is_online is False


def test_build_online_provider_from_env_requires_api_key(monkeypatch) -> None:
    import pytest

    from aura.ai.connectivity_router import build_online_provider_from_env

    monkeypatch.delenv("AURA_OPENAI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="AURA_OPENAI_API_KEY"):
        build_online_provider_from_env()


def test_ask_online_ai_returns_response_and_closes_provider(monkeypatch) -> None:
    import asyncio

    from aura.ai.connectivity_router import ConnectivityMode, ask_online_ai
    from aura.ai.contracts import GenerationResponse

    monkeypatch.setenv("AURA_OPENAI_BASE_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("AURA_OPENAI_API_KEY", "sk-test-secret-value")
    monkeypatch.setenv("AURA_ONLINE_MODEL", "gpt-4o-mini")

    closed = {"value": False}
    initialized = {"value": False}

    class FakeProvider:
        def __init__(self, config) -> None:
            self.config = config

        async def initialize(self) -> None:
            initialized["value"] = True

        async def generate(self, request) -> GenerationResponse:
            assert request.model_id == "gpt-4o-mini"
            assert request.messages[-1].content == "Ping online AI"
            return GenerationResponse(
                provider_id="openai_compatible",
                model_id="gpt-4o-mini",
                content="Online routing confirmed.",
            )

        async def close(self) -> None:
            closed["value"] = True

    monkeypatch.setattr("aura.ai.connectivity_router.probe_internet", lambda **kwargs: True)
    monkeypatch.setattr(
        "aura.ai.providers.openai_compatible.provider.OpenAICompatibleProvider",
        FakeProvider,
    )

    reply = asyncio.run(ask_online_ai("Ping online AI", mode=ConnectivityMode.AUTO))
    assert reply == "Online routing confirmed."
    assert initialized["value"] is True
    assert closed["value"] is True


def test_mainwindow_cross_thread_mode_filter_and_status_bar(tmp_path) -> None:
    import logging
    import sys
    import threading
    from types import SimpleNamespace

    from PySide6.QtCore import qInstallMessageHandler
    from PySide6.QtWidgets import QApplication

    from aura.core.application import Application
    from aura.core.config import Settings
    from aura.ui.bridge import AsyncBackendBridge
    from aura.ui.main_window import MainWindow

    app = QApplication.instance() or QApplication([])
    qt_warnings: list[str] = []
    slot_errors: list[str] = []
    prev_qt = qInstallMessageHandler(lambda _m, _c, msg: qt_warnings.append(msg))
    prev_hook = sys.excepthook
    sys.excepthook = lambda et, ev, _tb: slot_errors.append(f"{et.__name__}: {ev}")

    settings = Settings(_env_file=None, data_dir=tmp_path / "aura_data")
    application = Application(settings, logging.getLogger("aura.test.connectivity"))
    bridge = AsyncBackendBridge(application)
    win = MainWindow(bridge, enable_tray=False)
    try:
        fake_models = [
            SimpleNamespace(
                provider_id="ollama",
                model_id="qwen3-vl:8b-instruct",
                display_name="qwen3-vl:8b-instruct",
            ),
            SimpleNamespace(
                provider_id="openai",
                model_id="openai/gpt-oss-120b",
                display_name="gpt-oss-120b",
            ),
        ]
        fake_ai = SimpleNamespace(
            list_models=lambda: fake_models,
            select_model=lambda _pid, _mid: None,
        )

        with patch("aura.ai.connectivity_router.probe_internet", return_value=False):
            route_thread = threading.Thread(
                target=lambda: win._apply_connectivity_route(fake_ai),
                name="sim-aura-asyncio-loop",
            )
            route_thread.start()
            route_thread.join(timeout=5.0)
            assert not route_thread.is_alive()
            app.processEvents()
            assert "qwen3-vl:8b-instruct" in win.statusBar().currentMessage()

            status_thread = threading.Thread(
                target=lambda: win._show_status_message("Worker thread status test", 3000),
                name="sim-aura-status-worker",
            )
            status_thread.start()
            status_thread.join(timeout=5.0)
            assert not status_thread.is_alive()
            app.processEvents()
            assert win.statusBar().currentMessage() == "Worker thread status test"

        thread_warnings = [
            w for w in qt_warnings if "different thread" in w or "startTimer" in w
        ]
        assert not slot_errors, f"Unexpected slot errors: {slot_errors}"
        assert not thread_warnings, f"Qt thread warnings: {thread_warnings}"
    finally:
        win.close()
        app.processEvents()
        sys.excepthook = prev_hook
        qInstallMessageHandler(prev_qt)
        episodic_store = getattr(application, "_episodic_store", None)
        if episodic_store is not None:
            episodic_store.close()

def test_poll_connectivity_async_uses_configured_base_url(monkeypatch):
    import threading
    from types import SimpleNamespace

    from aura.ui.main_window import MainWindow

    done = threading.Event()
    captured = []
    emitted = []

    def _fake_probe(probe_url="", timeout_seconds=1.5):
        captured.append((probe_url, timeout_seconds))
        return True

    def _fake_emit(value):
        emitted.append(value)
        done.set()

    monkeypatch.setenv("AURA_OPENAI_BASE_URL", "https://api.groq.com/openai/v1")
    monkeypatch.setattr("aura.ai.connectivity_router.probe_internet", _fake_probe)

    stub = SimpleNamespace(
        _connectivity_mode="auto",
        _connectivity_probe_running=False,
        _connectivity_probed=SimpleNamespace(emit=_fake_emit),
    )
    MainWindow._poll_connectivity_async(stub)
    assert done.wait(timeout=2.0)
    assert captured == [("https://api.groq.com/openai/v1", 1.5)]
    assert emitted == [True]
    assert stub._connectivity_probe_running is False


def test_apply_mode_and_filter_models_reuses_probed_online_without_probing(monkeypatch):
    from types import SimpleNamespace

    from aura.ui.main_window import MainWindow

    def _must_not_probe(*_args, **_kwargs):
        raise AssertionError("probe_internet must not run when probed_online is supplied")

    monkeypatch.setattr("aura.ai.connectivity_router.probe_internet", _must_not_probe)

    seen_indicators = []
    model = SimpleNamespace(provider_id="groq", model_id="openai/gpt-oss-120b")
    stub = SimpleNamespace(
        _is_on_gui_thread=lambda: True,
        _all_models=[model],
        _connectivity_mode="auto",
        _user_selected_models={},
        _last_auto_selected_model=None,
        _update_auto_mode_indicator=lambda *, is_online: seen_indicators.append(is_online),
        _pick_preferred_model=lambda ms, _pref: ms[0] if ms else None,
        _resolve_ai_manager=lambda: None,
        statusBar=lambda: SimpleNamespace(showMessage=lambda *_args: None),
    )
    assert MainWindow._apply_mode_and_filter_models(stub, probed_online=True) is True
    assert seen_indicators == [True]

    forwarded = []
    stub_h = SimpleNamespace(
        _connectivity_mode="auto",
        _last_probed_online=False,
        _last_auto_selected_model=("ollama", "gemma3:4b"),
        _all_models=[model],
        _apply_mode_and_filter_models=lambda **kw: forwarded.append(kw),
    )
    MainWindow._handle_connectivity_probe_result(stub_h, True)
    assert forwarded == [{"probed_online": True}]
