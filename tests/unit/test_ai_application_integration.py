"""Tests for AI settings validation and Application lifecycle integration."""

import logging
from pathlib import Path

import pytest
from pydantic import ValidationError

from aura.ai import AIProviderManager, ProviderCapabilities
from aura.ai.providers.ollama import OllamaProvider
from aura.core.application import Application
from aura.core.config import Settings
from aura.core.lifecycle import LifecycleState


def _make_settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(_env_file=None, data_dir=tmp_path, **overrides)


def test_settings_ai_defaults_and_derived_configs(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)

    assert settings.ollama_base_url == "http://127.0.0.1:11434"
    assert settings.ollama_connect_timeout_seconds == 3.0
    assert settings.ollama_read_timeout_seconds == 120.0
    assert settings.ai_default_model is None
    assert settings.ai_retry_max_attempts == 1

    ollama_config = settings.to_ollama_config()
    assert ollama_config.base_url == "http://127.0.0.1:11434"
    assert settings.to_retry_policy().max_attempts == 1


def test_settings_rejects_remote_ollama_url_and_blank_default_model(tmp_path: Path) -> None:
    with pytest.raises(ValidationError):
        _make_settings(tmp_path, ollama_base_url="http://example.com:11434")

    with pytest.raises(ValidationError):
        _make_settings(tmp_path, ai_default_model="   ")

    with pytest.raises(ValidationError):
        _make_settings(tmp_path, ai_retry_max_attempts=6)


def test_settings_reads_ai_environment_variables(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AURA_OLLAMA_BASE_URL", "http://localhost:11435")
    monkeypatch.setenv("AURA_AI_DEFAULT_MODEL", " qwen2.5:3b ")
    monkeypatch.setenv("AURA_AI_RETRY_MAX_ATTEMPTS", "3")

    settings = _make_settings(tmp_path)

    assert settings.ollama_base_url == "http://localhost:11435"
    assert settings.ai_default_model == "qwen2.5:3b"
    assert settings.ai_retry_max_attempts == 3


@pytest.mark.asyncio
async def test_application_wires_ai_manager_lazily_and_shuts_down_cleanly(
    tmp_path: Path,
) -> None:
    settings = _make_settings(
        tmp_path,
        ai_default_model="qwen2.5:3b",
        ai_retry_max_attempts=2,
    )
    logger = logging.getLogger("test.aura.ai.application")
    application = Application(settings, logger)

    assert AIProviderManager in application.registered_service_keys
    assert application.resolve_service(AIProviderManager) is application.ai_manager
    assert application.ai_manager.provider_ids == ("ollama",)
    assert application.ai_manager.default_retry_policy.max_attempts == 2
    assert not application.ai_manager.is_initialized("ollama")

    selected = application.ai_manager.selected_model
    assert selected is not None
    assert selected.provider_id == "ollama"
    assert selected.model_id == "qwen2.5:3b"
    assert selected.capabilities == ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=True,
    )

    # AIProviderManager starts after SessionManager and before TaskManager.
    names = application._lifecycle.component_names
    assert names.index("session_manager") < names.index("ai_provider_manager")
    assert names.index("ai_provider_manager") < names.index("task_manager")

    await application.start()
    assert application.state is LifecycleState.RUNNING
    assert not application.ai_manager.is_initialized("ollama")

    await application.shutdown()
    assert application.state is LifecycleState.STOPPED

    ollama = application.ai_manager.get_provider("ollama")
    assert isinstance(ollama, OllamaProvider)
    assert ollama.is_closed is True
