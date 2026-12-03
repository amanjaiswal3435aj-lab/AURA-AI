"""Validated HTTPS-only configuration for OpenAI-compatible cloud AI providers."""

from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator


class OpenAICompatibleConfig(BaseModel):
    """Configuration for an OpenAI-compatible HTTPS API endpoint.

    Secrets are wrapped in ``SecretStr`` so they are redacted in reprs and
    never exposed to logs. Redirects are disabled at the transport layer so
    bearer tokens cannot be forwarded to third-party hosts.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    provider_id: str = Field(default="openai_compatible", min_length=1, max_length=100)
    base_url: str = "https://api.openai.com/v1"
    api_key: SecretStr
    verify_on_initialize: bool = False
    connect_timeout_seconds: float = Field(default=5.0, gt=0.0, le=60.0)
    read_timeout_seconds: float = Field(default=60.0, gt=0.0, le=600.0)
    write_timeout_seconds: float = Field(default=15.0, gt=0.0, le=60.0)
    pool_timeout_seconds: float = Field(default=5.0, gt=0.0, le=60.0)
    max_connections: int = Field(default=5, ge=1, le=20)
    max_keepalive_connections: int = Field(default=2, ge=0, le=20)

    @field_validator("base_url")
    @classmethod
    def validate_https_base_url(cls, value: str) -> str:
        """Require a clean HTTPS URL without embedded credentials, query, or fragment."""
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Cloud provider base URL is malformed.") from exc

        if parsed.scheme.lower() != "https":
            raise ValueError("Cloud provider base URL must use HTTPS.")

        hostname = (parsed.hostname or "").lower()
        if not hostname:
            raise ValueError("Cloud provider base URL must include a host.")

        if parsed.username is not None or parsed.password is not None:
            raise ValueError("Cloud provider base URL must not contain credentials.")

        if parsed.query or parsed.fragment:
            raise ValueError("Cloud provider base URL must not contain a query or fragment.")

        if port is not None and not 1 <= port <= 65535:
            raise ValueError("Cloud provider base URL port must be between 1 and 65535.")

        authority_host = f"[{hostname}]" if ":" in hostname else hostname
        authority = f"{authority_host}:{port}" if port is not None else authority_host
        normalized_path = parsed.path.rstrip("/")
        return f"https://{authority}{normalized_path}"

    @field_validator("api_key")
    @classmethod
    def validate_non_empty_api_key(cls, value: SecretStr) -> SecretStr:
        """Reject empty or whitespace-only API keys without exposing the secret."""
        secret = value.get_secret_value().strip()
        if not secret:
            raise ValueError("API key must be a non-empty string.")
        return SecretStr(secret)

    @model_validator(mode="after")
    def validate_connection_pool(self) -> OpenAICompatibleConfig:
        """Ensure the keep-alive pool cannot exceed total connection capacity."""
        if self.max_keepalive_connections > self.max_connections:
            raise ValueError("max_keepalive_connections cannot exceed max_connections.")
        return self
