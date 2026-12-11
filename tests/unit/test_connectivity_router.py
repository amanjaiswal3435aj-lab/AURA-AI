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
