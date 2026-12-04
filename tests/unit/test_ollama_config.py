"""Tests for local Ollama provider configuration."""

import pytest
from pydantic import ValidationError

from aura.ai.providers.ollama.config import OllamaProviderConfig


def test_default_configuration_targets_local_ollama() -> None:
    config = OllamaProviderConfig()

    assert config.base_url == "http://127.0.0.1:11434"
    assert config.connect_timeout_seconds == 3.0
    assert config.read_timeout_seconds == 120.0
    assert config.max_connections == 5
    assert config.max_keepalive_connections == 2


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("http://localhost", "http://localhost:11434"),
        ("http://localhost:12000/", "http://localhost:12000"),
        ("http://127.0.0.1:11435", "http://127.0.0.1:11435"),
        ("http://[::1]:11434", "http://[::1]:11434"),
    ],
)
def test_valid_loopback_urls_are_normalized(base_url: str, expected: str) -> None:
    assert OllamaProviderConfig(base_url=base_url).base_url == expected


@pytest.mark.parametrize(
    "base_url",
    [
        "https://127.0.0.1:11434",
        "http://example.com:11434",
        "http://192.168.1.20:11434",
        "http://10.0.0.5:11434",
        "http://127.0.0.1:11434/api",
        "http://127.0.0.1:11434?token=value",
        "http://127.0.0.1:11434#fragment",
        "http://user:password@127.0.0.1:11434",
        "http://127.0.0.1:70000",
        "not-a-url",
    ],
)
def test_non_loopback_or_malformed_urls_are_rejected(base_url: str) -> None:
    with pytest.raises(ValidationError):
        OllamaProviderConfig(base_url=base_url)


@pytest.mark.parametrize(
    "field",
    [
        "connect_timeout_seconds",
        "read_timeout_seconds",
        "write_timeout_seconds",
        "pool_timeout_seconds",
    ],
)
def test_non_positive_timeouts_are_rejected(field: str) -> None:
    with pytest.raises(ValidationError):
        OllamaProviderConfig(**{field: 0})


def test_connection_pool_limits_are_validated() -> None:
    with pytest.raises(ValidationError):
        OllamaProviderConfig(max_connections=2, max_keepalive_connections=3)


def test_configuration_is_immutable() -> None:
    config = OllamaProviderConfig()

    with pytest.raises(ValidationError):
        config.base_url = "http://localhost:12000"  # type: ignore[misc]


def test_unknown_configuration_fields_are_rejected() -> None:
    with pytest.raises(ValidationError):
        OllamaProviderConfig(unexpected_option=True)  # type: ignore[call-arg]
