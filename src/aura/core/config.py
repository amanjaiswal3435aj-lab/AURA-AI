"""Validated application settings for AURA AI."""

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from aura.ai.providers.ollama.config import OllamaProviderConfig
from aura.ai.resilience import RetryPolicy

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def default_data_dir() -> Path:
    """Return a per-user data directory outside the source repository."""
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        return Path(local_app_data) / "AURA AI"
    return Path.home() / ".local" / "share" / "AURA AI"


class Settings(BaseSettings):
    """Validated configuration loaded from AURA_* environment variables and .env."""

    model_config = SettingsConfigDict(
        env_prefix="AURA_",
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        validate_default=True,
    )

    app_name: str = Field(default="AURA AI", min_length=1, max_length=80)
    environment: Literal["development", "testing", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    data_dir: Path = Field(default_factory=default_data_dir)

    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_connect_timeout_seconds: float = Field(default=3.0, gt=0.0, le=60.0)
    ollama_read_timeout_seconds: float = Field(default=120.0, gt=0.0, le=600.0)
    ai_default_model: str | None = Field(default=None, max_length=200)
    ai_retry_max_attempts: int = Field(default=1, ge=1, le=5)

    @field_validator("data_dir")
    @classmethod
    def normalize_data_dir(cls, value: Path) -> Path:
        """Expand user notation and normalize the data directory to an absolute path."""
        return value.expanduser().resolve()

    @field_validator("ai_default_model")
    @classmethod
    def normalize_default_model(cls, value: str | None) -> str | None:
        """Strip whitespace and reject blank model names when configured."""
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("ai_default_model must not be empty.")
        return stripped

    @model_validator(mode="after")
    def validate_ai_settings(self) -> Settings:
        """Validate derived AI provider and resilience settings eagerly."""
        ollama_config = self.to_ollama_config()
        self.ollama_base_url = ollama_config.base_url
        self.to_retry_policy()
        return self

    def to_ollama_config(self) -> OllamaProviderConfig:
        """Build validated local-only Ollama provider configuration."""
        return OllamaProviderConfig(
            base_url=self.ollama_base_url,
            connect_timeout_seconds=self.ollama_connect_timeout_seconds,
            read_timeout_seconds=self.ollama_read_timeout_seconds,
        )

    def to_retry_policy(self) -> RetryPolicy:
        """Build validated default retry policy for AI provider execution."""
        return RetryPolicy(max_attempts=self.ai_retry_max_attempts)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the cached application settings instance."""
    return Settings()
