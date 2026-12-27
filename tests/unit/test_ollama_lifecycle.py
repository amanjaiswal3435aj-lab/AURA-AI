"""Unit tests for Ollama /api/ps lifecycle, switching, and exit cleanup."""

from __future__ import annotations

import io
import json
import urllib.request
from types import SimpleNamespace
from typing import Any

import pytest

from aura.routing import reflex_router
from aura.ui.main_window import MainWindow


def _json_response(payload: dict[str, Any]) -> io.BytesIO:
    return io.BytesIO(json.dumps(payload).encode("utf-8"))


def test_list_loaded_ollama_models_queries_api_ps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str, float]] = []

    def fake_urlopen(req: Any, timeout: float = 3.0) -> io.BytesIO:
        calls.append((req.full_url, req.get_method(), timeout))
        return _json_response(
            {
                "models": [
                    {"name": "gemma3:4b"},
                    {"model": "qwen3-vl:8b-instruct"},
                    {"name": ""},
                    "invalid-entry",
                ]
            }
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    loaded = reflex_router.list_loaded_ollama_models(
        base_url="http://127.0.0.1:11434/",
        timeout=2.5,
    )

    assert loaded == ["gemma3:4b", "qwen3-vl:8b-instruct"]
    assert calls == [("http://127.0.0.1:11434/api/ps", "GET", 2.5)]


def test_list_loaded_models_returns_empty_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_urlopen(req: Any, timeout: float = 3.0) -> io.BytesIO:
        raise OSError(f"unreachable: {req.full_url} ({timeout}s)")

    monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)

    assert reflex_router.list_loaded_ollama_models() == []


def test_switch_ollama_model_evicts_non_target_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ps_requests: list[str] = []
    evicted: list[tuple[str, str]] = []

    def fake_urlopen(req: Any, timeout: float = 3.0) -> io.BytesIO:
        assert timeout > 0
        ps_requests.append(req.full_url)
        return _json_response(
            {
                "models": [
                    {"name": "qwen3-vl:8b-instruct"},
                    {"name": "qwen2.5-coder:7b"},
                ]
            }
        )

    def fake_unload(
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        timeout: float = 2.0,
    ) -> bool:
        assert timeout > 0
        evicted.append((model, base_url))
        return True

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(reflex_router, "unload_ollama_model", fake_unload)

    result = reflex_router.switch_ollama_model(
        current_model="gemma3:4b",
        target_model="qwen2.5-coder:7b",
        base_url="http://127.0.0.1:11434",
    )

    assert result == "qwen2.5-coder:7b"
    assert ps_requests == ["http://127.0.0.1:11434/api/ps"]
    assert evicted == [
        ("gemma3:4b", "http://127.0.0.1:11434"),
        ("qwen3-vl:8b-instruct", "http://127.0.0.1:11434"),
    ]


def test_switch_ollama_model_evicts_all_for_cloud_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    evicted: list[str] = []

    def fake_urlopen(req: Any, timeout: float = 3.0) -> io.BytesIO:
        assert req.full_url.endswith("/api/ps")
        assert timeout > 0
        return _json_response({"models": [{"name": "gemma3:4b"}]})

    def fake_unload(
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        timeout: float = 2.0,
    ) -> bool:
        assert base_url and timeout > 0
        evicted.append(model)
        return True

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(reflex_router, "unload_ollama_model", fake_unload)

    result = reflex_router.switch_ollama_model(current_model=None, target_model="")

    assert result == ""
    assert evicted == ["gemma3:4b"]


def test_unload_all_ollama_models_evicts_from_ps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ps_requests: list[tuple[str, float]] = []
    evict_calls: list[tuple[str, str, float]] = []

    def fake_urlopen(req: Any, timeout: float = 3.0) -> io.BytesIO:
        ps_requests.append((req.full_url, timeout))
        return _json_response(
            {
                "models": [
                    {"name": "gemma3:4b"},
                    {"name": "qwen3-vl:8b-instruct"},
                ]
            }
        )

    def fake_unload(
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        timeout: float = 2.0,
    ) -> bool:
        evict_calls.append((model, base_url, timeout))
        return model == "gemma3:4b"

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(reflex_router, "unload_ollama_model", fake_unload)

    unloaded = reflex_router.unload_all_ollama_models(
        base_url="http://127.0.0.1:11434",
        timeout=1.5,
    )

    assert ps_requests == [("http://127.0.0.1:11434/api/ps", 1.5)]
    assert evict_calls == [
        ("gemma3:4b", "http://127.0.0.1:11434", 1.5),
        ("qwen3-vl:8b-instruct", "http://127.0.0.1:11434", 1.5),
    ]
    assert unloaded == ["gemma3:4b"]


def test_unload_ollama_on_exit_skips_under_pytest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_ollama_lifecycle.py::active")
    called: list[str] = []

    def fail_unload_all(timeout: float = 2.0) -> list[str]:
        called.append(f"all:{timeout}")
        return []

    def fail_unload_one(model: str, timeout: float = 2.0) -> bool:
        called.append(f"one:{model}:{timeout}")
        return True

    monkeypatch.setattr(reflex_router, "unload_all_ollama_models", fail_unload_all)
    monkeypatch.setattr(reflex_router, "unload_ollama_model", fail_unload_one)

    stub = SimpleNamespace(_active_ollama_model="gemma3:4b")
    MainWindow._unload_ollama_on_exit(stub)  # type: ignore[arg-type]

    assert called == []


def test_unload_ollama_on_exit_evicts_outside_pytest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    all_timeouts: list[float] = []
    fallback_calls: list[tuple[str, float]] = []

    def fake_unload_all(timeout: float = 2.0) -> list[str]:
        all_timeouts.append(timeout)
        return ["qwen3-vl:8b-instruct"]

    def fake_unload_one(model: str, timeout: float = 2.0) -> bool:
        fallback_calls.append((model, timeout))
        return True

    monkeypatch.setattr(reflex_router, "unload_all_ollama_models", fake_unload_all)
    monkeypatch.setattr(reflex_router, "unload_ollama_model", fake_unload_one)

    # Active model missing from /api/ps results triggers fallback eviction
    stub_missing = SimpleNamespace(_active_ollama_model="gemma3:4b")
    MainWindow._unload_ollama_on_exit(stub_missing)  # type: ignore[arg-type]

    # Active model already evicted by /api/ps does not trigger a duplicate call
    stub_already = SimpleNamespace(_active_ollama_model="qwen3-vl:8b-instruct")
    MainWindow._unload_ollama_on_exit(stub_already)  # type: ignore[arg-type]

    assert all_timeouts == [2.0, 2.0]
    assert fallback_calls == [("gemma3:4b", 2.0)]


def test_load_ollama_model_posts_forever_payload_and_logs_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[str, dict[str, Any], float]] = []

    def fake_urlopen(req: Any, timeout: float = 120.0) -> io.BytesIO:
        captured.append((req.full_url, json.loads(req.data.decode("utf-8")), timeout))
        return _json_response({"done": True})

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert reflex_router.load_ollama_model("") is False
    ok = reflex_router.load_ollama_model(
        "gemma3:4b",
        base_url="http://127.0.0.1:11434/",
        keep_alive=-1,
        timeout=90.0,
        num_ctx=4096,
    )
    assert ok is True
    assert captured == [
        (
            "http://127.0.0.1:11434/api/generate",
            {
                "model": "gemma3:4b",
                "prompt": "",
                "stream": False,
                "keep_alive": -1,
                "options": {"num_ctx": 4096},
            },
            90.0,
        )
    ]

    def failing_urlopen(req: Any, timeout: float = 120.0) -> io.BytesIO:
        raise OSError(f"boom: {req.full_url} ({timeout}s)")

    monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)
    assert reflex_router.load_ollama_model("gemma3:4b") is False


def test_wait_for_ollama_eviction_polls_until_cleared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshots = iter(
        [
            ["gemma3:4b"],
            ["gemma3:4b"],
            ["qwen2.5-coder:7b"],
        ]
    )

    monkeypatch.setattr(
        reflex_router,
        "list_loaded_ollama_models",
        lambda base_url="http://127.0.0.1:11434", timeout=3.0: next(snapshots, []),
    )
    assert (
        reflex_router.wait_for_ollama_eviction(
            "qwen2.5-coder:7b",
            timeout=2.0,
            poll_interval=0.01,
        )
        is True
    )

    monkeypatch.setattr(
        reflex_router,
        "list_loaded_ollama_models",
        lambda base_url="http://127.0.0.1:11434", timeout=3.0: ["gemma3:4b"],
    )
    assert (
        reflex_router.wait_for_ollama_eviction(
            "qwen2.5-coder:7b",
            timeout=0.03,
            poll_interval=0.01,
        )
        is False
    )


def test_main_window_switch_and_load_orders_evict_wait_preload_and_skips_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    events: list[str] = []

    monkeypatch.setattr(
        reflex_router,
        "switch_ollama_model",
        lambda prev, target, base_url="http://127.0.0.1:11434": (
            events.append(f"evict:{prev}->{target}@{base_url}") or target
        ),
    )
    monkeypatch.setattr(
        reflex_router,
        "wait_for_ollama_eviction",
        lambda excluded="", base_url="http://127.0.0.1:11434", timeout=5.0: (
            events.append(f"wait:{excluded}") or True
        ),
    )

    def _fake_load(
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        keep_alive: int | str = -1,
        timeout: float = 120.0,
        num_ctx: int | None = None,
    ) -> bool:
        events.append(f"load:{model}:ka={keep_alive}:t={timeout}:ctx={num_ctx}@{base_url}")
        return True

    monkeypatch.setattr(reflex_router, "load_ollama_model", _fake_load)

    stub = SimpleNamespace(
        _ollama_op_lock=threading.Lock(),
        _ollama_switch_seq=1,
        _force_closing=False,
        _resolve_ollama_settings=lambda: ("http://127.0.0.1:11434", 75.0, 4096),
    )

    # Normal Ollama switch: evict -> wait -> preload Forever with num_ctx
    assert (
        MainWindow._run_ollama_switch_and_load(
            stub,  # type: ignore[arg-type]
            prev_model="gemma3:4b",
            target_model="qwen2.5-coder:7b",
            seq=1,
        )
        is True
    )
    assert events == [
        "evict:gemma3:4b->qwen2.5-coder:7b@http://127.0.0.1:11434",
        "wait:qwen2.5-coder:7b",
        "load:qwen2.5-coder:7b:ka=-1:t=75.0:ctx=4096@http://127.0.0.1:11434",
    ]

    # Cloud target evicts and skips preload
    events.clear()
    stub._ollama_switch_seq = 2
    assert (
        MainWindow._run_ollama_switch_and_load(
            stub,  # type: ignore[arg-type]
            prev_model="qwen2.5-coder:7b",
            target_model="",
            seq=2,
        )
        is True
    )
    assert events == ["evict:qwen2.5-coder:7b->@http://127.0.0.1:11434"]

    # Stale sequence aborts without touching Ollama
    events.clear()
    stub._ollama_switch_seq = 3
    assert (
        MainWindow._run_ollama_switch_and_load(
            stub,  # type: ignore[arg-type]
            prev_model="qwen2.5-coder:7b",
            target_model="qwen3-vl:8b-instruct",
            seq=2,
        )
        is False
    )
    assert events == []


def test_main_window_switch_and_load_evicts_if_closing_mid_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading

    events: list[str] = []
    stub = SimpleNamespace(
        _ollama_op_lock=threading.Lock(),
        _ollama_switch_seq=4,
        _force_closing=False,
        _resolve_ollama_settings=lambda: ("http://127.0.0.1:11434", 60.0, 4096),
    )

    monkeypatch.setattr(
        reflex_router,
        "switch_ollama_model",
        lambda prev, target, base_url="http://127.0.0.1:11434": target,
    )
    monkeypatch.setattr(
        reflex_router,
        "wait_for_ollama_eviction",
        lambda excluded="", base_url="http://127.0.0.1:11434", timeout=5.0: True,
    )

    def _load_while_closing(
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        keep_alive: int | str = -1,
        timeout: float = 120.0,
        num_ctx: int | None = None,
    ) -> bool:
        events.append(f"load:{model}")
        stub._force_closing = True
        return True

    def _evict(
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        timeout: float = 5.0,
    ) -> bool:
        events.append(f"evict_after_close:{model}:{timeout}")
        return True

    monkeypatch.setattr(reflex_router, "load_ollama_model", _load_while_closing)
    monkeypatch.setattr(reflex_router, "unload_ollama_model", _evict)

    ok = MainWindow._run_ollama_switch_and_load(
        stub,  # type: ignore[arg-type]
        prev_model="qwen2.5-coder:7b",
        target_model="qwen3-vl:8b-instruct",
        seq=4,
    )
    assert ok is False
    assert events == [
        "load:qwen3-vl:8b-instruct",
        "evict_after_close:qwen3-vl:8b-instruct:5.0",
    ]
