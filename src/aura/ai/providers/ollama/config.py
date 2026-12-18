"""Validated, local-only configuration for the Ollama provider."""

from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class OllamaProviderConfig(BaseModel):
    """Configuration for connecting to a local Ollama HTTP server.

    The host is deliberately restricted to loopback addresses. AURA does not
    use this adapter to connect to Ollama Cloud or arbitrary remote endpoints.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    base_url: str = "http://127.0.0.1:11434"
    connect_timeout_seconds: float = Field(default=3.0, gt=0.0, le=60.0)
    read_timeout_seconds: float = Field(default=120.0, gt=0.0, le=600.0)
    write_timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)
    pool_timeout_seconds: float = Field(default=3.0, gt=0.0, le=60.0)
    max_connections: int = Field(default=5, ge=1, le=20)
    max_keepalive_connections: int = Field(default=2, ge=0, le=20)
    num_ctx: int | None = Field(default=None, ge=256, le=131072)

    @field_validator("base_url")
    @classmethod
    def validate_local_base_url(cls, value: str) -> str:
        """Require a plain HTTP URL whose host is an explicit loopback address."""
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Ollama base URL is malformed.") from exc

        if parsed.scheme.lower() != "http":
            raise ValueError("Ollama base URL must use plain HTTP.")

        hostname = (parsed.hostname or "").lower()
        if hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("Ollama base URL must target localhost or a loopback IP.")

        if parsed.username is not None or parsed.password is not None:
            raise ValueError("Ollama base URL must not contain credentials.")

        if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("Ollama base URL must not contain a path, query, or fragment.")

        effective_port = 11434 if port is None else port
        if not 1 <= effective_port <= 65535:
            raise ValueError("Ollama base URL port must be between 1 and 65535.")

        authority_host = f"[{hostname}]" if ":" in hostname else hostname
        return f"http://{authority_host}:{effective_port}"

    @model_validator(mode="after")
    def validate_connection_pool(self) -> OllamaProviderConfig:
        """Ensure the keep-alive pool cannot exceed total connection capacity."""
        if self.max_keepalive_connections > self.max_connections:
            raise ValueError("max_keepalive_connections cannot exceed max_connections.")
        return self
