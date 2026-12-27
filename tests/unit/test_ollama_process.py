"""Unit tests for ManagedOllamaProcess lifecycle, non-blocking warmup, and test gating."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

from aura.ai.providers.ollama_process import ManagedOllamaProcess


def test_should_auto_manage_respects_testing_and_env_flags(monkeypatch) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("AURA_DISABLE_MANAGED_OLLAMA", raising=False)

    assert ManagedOllamaProcess.should_auto_manage("development") is True
    assert ManagedOllamaProcess.should_auto_manage("testing") is False

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/unit/test_example.py::test_one")
    assert ManagedOllamaProcess.should_auto_manage("development") is False

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setenv("AURA_DISABLE_MANAGED_OLLAMA", "1")
    assert ManagedOllamaProcess.should_auto_manage("development") is False


def test_ensure_running_does_not_spawn_when_already_reachable() -> None:
    mgr = ManagedOllamaProcess(enabled=True)
    with (
        patch("aura.ai.providers.ollama_process._is_ollama_reachable", return_value=True),
        patch("aura.ai.providers.ollama_process.subprocess.Popen") as mock_popen,
    ):
        assert mgr.ensure_running() is True
        assert mgr.owned_by_aura is False
        mock_popen.assert_not_called()


def test_ensure_running_spawns_and_stop_terminates_only_owned_pid() -> None:
    fake_proc = MagicMock()
    fake_proc.pid = 42424
    fake_proc.poll.return_value = None

    mgr = ManagedOllamaProcess(enabled=True, startup_timeout_seconds=2.0)
    with (
        patch(
            "aura.ai.providers.ollama_process._is_ollama_reachable",
            side_effect=[False, True],
        ),
        patch(
            "aura.ai.providers.ollama_process._resolve_ollama_executable",
            return_value="C:/Ollama/ollama.exe",
        ),
        patch("aura.ai.providers.ollama_process.subprocess.Popen", return_value=fake_proc),
        patch("aura.ai.providers.ollama_process.subprocess.run") as mock_run,
    ):
        assert mgr.ensure_running() is True
        assert mgr.owned_by_aura is True

        mgr.stop_if_owned()
        assert mgr.owned_by_aura is False
        fake_proc.terminate.assert_called_once()
        if mock_run.called:
            cmd = mock_run.call_args.args[0]
            assert "/PID" in cmd
            assert "42424" in cmd
            assert "/IM" not in cmd


def test_start_in_background_is_non_blocking_and_stops_cleanly() -> None:
    fake_proc = MagicMock()
    fake_proc.pid = 51515
    fake_proc.poll.return_value = None

    mgr = ManagedOllamaProcess(enabled=True, startup_timeout_seconds=15.0)
    with (
        patch("aura.ai.providers.ollama_process._is_ollama_reachable", return_value=False),
        patch(
            "aura.ai.providers.ollama_process._resolve_ollama_executable",
            return_value="C:/Ollama/ollama.exe",
        ),
        patch("aura.ai.providers.ollama_process.subprocess.Popen", return_value=fake_proc),
        patch("aura.ai.providers.ollama_process.subprocess.run"),
    ):
        t0 = time.monotonic()
        assert mgr.start_in_background() is True
        assert (time.monotonic() - t0) < 0.5

        time.sleep(0.05)
        t_stop = time.monotonic()
        mgr.stop_if_owned(timeout_seconds=2.0)
        assert (time.monotonic() - t_stop) < 2.0
        assert mgr.owned_by_aura is False


def test_start_in_background_skips_when_disabled() -> None:
    mgr = ManagedOllamaProcess(enabled=False)
    assert mgr.start_in_background() is False
