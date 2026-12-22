"""Hybrid local-first and cloud-escalation router for AURA AI."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from aura.core.config import DEFAULT_ROUTER_LOCAL_MODEL


class RouteTarget(StrEnum):
    """Target execution backend for a model request."""

    LOCAL_OLLAMA = "local_ollama"
    CLOUD = "cloud"


@dataclass(frozen=True, slots=True)
class RoutingDecision:
    """Result of evaluating a prompt for local vs. cloud routing."""

    target: RouteTarget
    model: str
    reason: str
    escalated: bool


_COMPLEXITY_KEYWORDS: tuple[str, ...] = (
    "architect",
    "architecture",
    "refactor",
    "debug",
    "algorithm",
    "proof",
    "derive",
    "optimize",
    "distributed",
    "benchmark",
    "multi-file",
)

_PRIVACY_KEYWORDS: tuple[str, ...] = (
    "password",
    "secret",
    "token",
    "api_key",
    "private key",
    "medical",
    "salary",
    "bank",
    "ssn",
)


class HybridModelRouter:
    """Route prompts to local Ollama by default and escalate complex tasks to cloud."""

    def __init__(
        self,
        *,
        local_model: str = DEFAULT_ROUTER_LOCAL_MODEL,
        cloud_model: str = "gpt-4o",
        cloud_enabled: bool = True,
        complexity_char_threshold: int = 240,
    ) -> None:
        self.local_model = local_model
        self.cloud_model = cloud_model
        self.cloud_enabled = cloud_enabled
        self.complexity_char_threshold = max(40, complexity_char_threshold)

    def decide(
        self,
        prompt: str,
        *,
        is_online: bool = True,
        require_local_only: bool = False,
        force_cloud: bool = False,
        context: dict[str, Any] | None = None,
    ) -> RoutingDecision:
        """Select LOCAL_OLLAMA or CLOUD for the incoming prompt."""
        lowered = prompt.lower()
        ctx = context or {}

        if require_local_only or ctx.get("local_only") is True:
            return RoutingDecision(
                target=RouteTarget.LOCAL_OLLAMA,
                model=self.local_model,
                reason="local_only_constraint",
                escalated=False,
            )

        if any(term in lowered for term in _PRIVACY_KEYWORDS):
            return RoutingDecision(
                target=RouteTarget.LOCAL_OLLAMA,
                model=self.local_model,
                reason="privacy_sensitive_prompt",
                escalated=False,
            )

        if not is_online or not self.cloud_enabled:
            return RoutingDecision(
                target=RouteTarget.LOCAL_OLLAMA,
                model=self.local_model,
                reason="offline_or_cloud_disabled",
                escalated=False,
            )

        has_complex_keyword = any(term in lowered for term in _COMPLEXITY_KEYWORDS)
        has_code_block = "```" in prompt or "def " in prompt or "class " in prompt
        is_long = len(prompt.strip()) >= self.complexity_char_threshold

        if force_cloud or has_complex_keyword or has_code_block or is_long:
            return RoutingDecision(
                target=RouteTarget.CLOUD,
                model=self.cloud_model,
                reason="complex_or_escalated_task",
                escalated=True,
            )

        return RoutingDecision(
            target=RouteTarget.LOCAL_OLLAMA,
            model=self.local_model,
            reason="low_latency_local_default",
            escalated=False,
        )

    def decide_tiered(
        self,
        prompt: str,
        *,
        is_online: bool = False,
        require_local_only: bool = False,
        has_image: bool = False,
        available_local_models: tuple[str, ...] = (),
    ):
        """Classify prompt into Reflex / Coder / Vision / Cloud tier."""
        from aura.routing.reflex_router import ReflexRouter

        tiered = ReflexRouter(
            cloud_model=self.cloud_model,
            cloud_enabled=self.cloud_enabled,
        )
        return tiered.decide(
            prompt,
            is_online=is_online,
            require_local_only=require_local_only,
            has_image=has_image,
            available_local_models=available_local_models,
        )
