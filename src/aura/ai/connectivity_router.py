"""Connectivity probe and online-to-offline fallback policy builder for AURA AI."""

from __future__ import annotations

import socket
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlparse

from aura.ai.resilience import FallbackPolicy, FallbackTarget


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
