"""Connectivity probe and online-to-offline fallback policy builder for AURA AI."""

from __future__ import annotations

import socket
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlparse

from aura.ai.resilience import FallbackPolicy, FallbackTarget
from aura.core.config import DEFAULT_OFFLINE_MODEL


class ConnectivityMode(StrEnum):
    """Execution routing mode for online and offline models."""

    AUTO = "auto"
    ONLINE = "online"
    OFFLINE = "offline"


@dataclass(frozen=True)
class RoutingDecision:
    """Resolved primary provider/model and fallback policy for a request."""

    provider_id: str
    model_id: str
    is_online: bool
    fallback_policy: FallbackPolicy


def probe_internet(
    probe_url: str = "https://api.openai.com/v1/models",
    timeout_seconds: float = 1.5,
) -> bool:
    """Return True if outbound TCP reachability to the configured online host succeeds."""
    parsed = urlparse(probe_url)
    host = parsed.hostname
    if not host:
        return False
    if host in {"localhost", "127.0.0.1", "::1"}:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=timeout_seconds):
            return True
    except OSError:
        return False


def resolve_online_offline_route(
    *,
    mode: ConnectivityMode | str = ConnectivityMode.AUTO,
    online_provider_id: str = "openai_compatible",
    online_model_id: str,
    offline_provider_id: str = "ollama",
    offline_model_id: str,
    probe_url: str = "https://api.openai.com/v1/models",
    timeout_seconds: float = 1.5,
    online_reachable: bool | None = None,
) -> RoutingDecision:
    """Resolve primary target and fallback policy across online and offline models."""
    resolved_mode = mode if isinstance(mode, ConnectivityMode) else ConnectivityMode(mode)

    if resolved_mode is ConnectivityMode.OFFLINE:
        return RoutingDecision(
            provider_id=offline_provider_id,
            model_id=offline_model_id,
            is_online=False,
            fallback_policy=FallbackPolicy(enabled=False, targets=(), allow_cross_provider=False),
        )

    is_online = (
        online_reachable
        if online_reachable is not None
        else probe_internet(probe_url=probe_url, timeout_seconds=timeout_seconds)
    )

    if resolved_mode is ConnectivityMode.ONLINE:
        return RoutingDecision(
            provider_id=online_provider_id,
            model_id=online_model_id,
            is_online=is_online,
            fallback_policy=FallbackPolicy(enabled=False, targets=(), allow_cross_provider=False),
        )

    if is_online:
        return RoutingDecision(
            provider_id=online_provider_id,
            model_id=online_model_id,
            is_online=True,
            fallback_policy=FallbackPolicy(
                enabled=True,
                allow_cross_provider=True,
                targets=(
                    FallbackTarget(
                        provider_id=offline_provider_id,
                        model_id=offline_model_id,
                    ),
                ),
            ),
        )

    return RoutingDecision(
        provider_id=offline_provider_id,
        model_id=offline_model_id,
        is_online=False,
        fallback_policy=FallbackPolicy(enabled=False, targets=(), allow_cross_provider=False),
    )


def get_online_api_key(
    api_key_env: str = "AURA_OPENAI_API_KEY",
    *,
    service_name: str = "aura-ai",
) -> str:
    """Resolve the online API key from env first, then Windows Credential Manager."""
    import os

    env_val = os.environ.get(api_key_env, "").strip()
    if env_val:
        return env_val
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return ""
    try:
        import keyring

        stored = keyring.get_password(service_name, api_key_env)
        return (stored or "").strip()
    except Exception:
        return ""


def build_online_provider_from_env(
    *,
    provider_id: str = "openai_compatible",
    base_url_env: str = "AURA_OPENAI_BASE_URL",
    api_key_env: str = "AURA_OPENAI_API_KEY",
    default_base_url: str = "https://api.openai.com/v1",
) -> object:
    """Build an OpenAICompatibleProvider from environment variables using SecretStr."""
    import os

    from pydantic import SecretStr

    from aura.ai.providers.openai_compatible.config import OpenAICompatibleConfig
    from aura.ai.providers.openai_compatible.provider import OpenAICompatibleProvider

    raw_key = get_online_api_key(api_key_env)
    if not raw_key:
        raise ValueError(f"Missing required environment variable '{api_key_env}'.")

    raw_base = os.environ.get(base_url_env, "").strip() or default_base_url
    config = OpenAICompatibleConfig(
        provider_id=provider_id,
        base_url=raw_base,
        api_key=SecretStr(raw_key),
        verify_on_initialize=False,
    )
    return OpenAICompatibleProvider(config)


async def ask_online_ai(
    prompt: str,
    *,
    mode: ConnectivityMode = ConnectivityMode.AUTO,
    online_provider_id: str = "openai_compatible",
    online_model_id: str | None = None,
    offline_provider_id: str = "ollama",
    offline_model_id: str = DEFAULT_OFFLINE_MODEL,
    timeout_seconds: float = 1.5,
) -> str:
    """Probe reachability, resolve routing, and query the online provider."""
    import os

    from aura.ai.contracts import GenerationRequest, Message, MessageRole

    cleaned_prompt = (prompt or "").strip()
    if not cleaned_prompt:
        raise ValueError("Prompt must be a non-empty string.")

    base_url = (
        os.environ.get("AURA_OPENAI_BASE_URL", "https://api.openai.com/v1").strip().rstrip("/")
    )
    resolved_online_model = (
        (online_model_id or "").strip()
        or os.environ.get("AURA_ONLINE_MODEL", "").strip()
        or "gpt-4o-mini"
    )
    probe_url = f"{base_url}/models" if base_url else None

    decision = resolve_online_offline_route(
        mode=mode,
        online_provider_id=online_provider_id,
        online_model_id=resolved_online_model,
        offline_provider_id=offline_provider_id,
        offline_model_id=offline_model_id,
        probe_url=probe_url,
        timeout_seconds=timeout_seconds,
    )
    if not decision.is_online:
        raise RuntimeError(
            f"Online route unavailable (selected '{decision.provider_id}:{decision.model_id}')."
        )

    provider = build_online_provider_from_env(provider_id=decision.provider_id)
    await provider.initialize()
    try:
        response = await provider.generate(
            GenerationRequest(
                model_id=decision.model_id,
                messages=(Message(role=MessageRole.USER, content=cleaned_prompt),),
            )
        )
        return response.content
    finally:
        await provider.close()
