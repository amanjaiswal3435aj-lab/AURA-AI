"""Deterministic retry and explicit fallback policies for AI provider execution."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from aura.ai.exceptions import (
    AIProviderError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)

_NonEmptyId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]

TRANSIENT_PROVIDER_ERRORS: tuple[type[AIProviderError], ...] = (
    ProviderTimeoutError,
    ProviderUnavailableError,
    ProviderRateLimitError,
)


def is_transient_provider_error(error: BaseException) -> bool:
    """Return whether an exception represents a retryable transient failure."""
    return isinstance(error, TRANSIENT_PROVIDER_ERRORS)


class RetryPolicy(BaseModel):
    """Bounded exponential backoff policy for transient AI provider failures."""

    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)

    max_attempts: int = Field(default=1, ge=1, le=5)
    initial_delay_seconds: float = Field(default=0.25, ge=0.0, le=10.0)
    backoff_multiplier: float = Field(default=2.0, ge=1.0, le=5.0)
    max_delay_seconds: float = Field(default=5.0, ge=0.0, le=30.0)

    def delay_for_retry(self, failed_attempt: int) -> float:
        """Return bounded wait duration in seconds after a 1-indexed failed attempt."""
        if failed_attempt < 1:
            raise ValueError("failed_attempt must be >= 1.")
        raw_delay = self.initial_delay_seconds * (
            self.backoff_multiplier ** (failed_attempt - 1)
        )
        return min(self.max_delay_seconds, raw_delay)


class FallbackTarget(BaseModel):
    """One explicit fallback provider/model destination."""

    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)

    provider_id: _NonEmptyId
    model_id: _NonEmptyId


class FallbackPolicy(BaseModel):
    """Explicit, opt-in fallback rules when a primary model fails transiently.

    Fallback is disabled by default. Cross-provider fallback (for example,
    failing over from a local runtime to a cloud API) is blocked unless
    ``allow_cross_provider=True`` is set explicitly.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)

    enabled: bool = False
    targets: tuple[FallbackTarget, ...] = ()
    allow_cross_provider: bool = False

    @field_validator("targets")
    @classmethod
    def validate_unique_targets(
        cls,
        targets: tuple[FallbackTarget, ...],
    ) -> tuple[FallbackTarget, ...]:
        """Reject duplicate fallback targets to prevent redundant retries."""
        seen: set[tuple[str, str]] = set()
        for target in targets:
            key = (target.provider_id, target.model_id)
            if key in seen:
                raise ValueError(
                    f"Duplicate fallback target '{target.provider_id}:{target.model_id}'."
                )
            seen.add(key)
        return targets
