"""Provider registry, model selection, execution orchestration, and lifecycle."""

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TypeVar

from pydantic import BaseModel, ConfigDict, Field

from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationRequest,
    GenerationResponse,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
)
from aura.ai.exceptions import (
    AIProviderError,
    ModelNotFoundError,
    ProviderConfigurationError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    UnsupportedProviderCapabilityError,
)
from aura.ai.provider import AIProvider
from aura.ai.resilience import (
    FallbackPolicy,
    RetryPolicy,
    is_transient_provider_error,
)
from aura.core.redaction import redact_secret_text

T = TypeVar("T")
SleepFunc = Callable[[float], Awaitable[None]]
ClockFunc = Callable[[], float]


def _redact_error_text(text: str, *, max_len: int = 300) -> str:
    """Scrub secret tokens from provider error messages before surfacing to UI or logs."""
    return redact_secret_text(text, max_len=max_len)


class ProviderDiscoveryFailure(BaseModel):
    """Structured failure captured when live model discovery fails for one provider."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider_id: str = Field(min_length=1, max_length=100)
    error_type: str = Field(min_length=1, max_length=100)
    message: str = Field(min_length=1, max_length=400)


class ModelDiscoveryReport(BaseModel):
    """Structured outcome returned by AIProviderManager.discover_models()."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    models: tuple[ModelMetadata, ...] = ()
    discovered_models: tuple[ModelMetadata, ...] = ()
    failures: tuple[ProviderDiscoveryFailure, ...] = ()

    @property
    def has_failures(self) -> bool:
        """Return whether one or more providers failed during discovery."""
        return bool(self.failures)

    @property
    def error_summary(self) -> str | None:
        """Return a concise combined error summary when discovery had failures."""
        if not self.failures:
            return None
        return "; ".join(f"{f.provider_id}: {f.message}" for f in self.failures)


class AIProviderManager:
    """Manage providers, registered models, resilient execution, and resource cleanup.

    Registration and selection are side-effect free. Providers are initialized
    lazily only through explicit asynchronous methods.
    """

    _MODEL_CAPABILITIES = (
        "text_generation",
        "streaming",
        "structured_output",
    )

    def __init__(
        self,
        *,
        default_retry_policy: RetryPolicy | None = None,
        default_fallback_policy: FallbackPolicy | None = None,
        sleep: SleepFunc = asyncio.sleep,
        clock: ClockFunc = time.monotonic,
    ) -> None:
        if default_retry_policy is not None and not isinstance(default_retry_policy, RetryPolicy):
            raise ProviderConfigurationError("default_retry_policy must be a RetryPolicy.")
        if default_fallback_policy is not None and not isinstance(
            default_fallback_policy,
            FallbackPolicy,
        ):
            raise ProviderConfigurationError("default_fallback_policy must be a FallbackPolicy.")

        self._providers: dict[str, AIProvider] = {}
        self._models: dict[tuple[str, str], ModelMetadata] = {}
        self._unavailable_models: set[tuple[str, str]] = set()
        self._initialization_locks: dict[str, asyncio.Lock] = {}
        self._initialized: set[str] = set()
        self._selected_model: tuple[str, str] | None = None
        self._default_model: tuple[str, str] | None = None
        self._default_retry_policy = default_retry_policy or RetryPolicy()
        self._default_fallback_policy = default_fallback_policy or FallbackPolicy()
        self._sleep = sleep
        self._clock = clock

    @property
    def provider_ids(self) -> tuple[str, ...]:
        """Return registered provider IDs in registration order."""
        return tuple(self._providers)

    @property
    def selected_model(self) -> ModelMetadata | None:
        """Return selected model metadata, if configured."""
        if self._selected_model is None:
            return None
        return self._models[self._selected_model]

    @property
    def default_model(self) -> ModelMetadata | None:
        """Return default model metadata, if configured."""
        if self._default_model is None:
            return None
        return self._models[self._default_model]

    @property
    def default_retry_policy(self) -> RetryPolicy:
        """Return the default retry policy applied to execution calls."""
        return self._default_retry_policy

    @property
    def default_fallback_policy(self) -> FallbackPolicy:
        """Return the default fallback policy applied to execution calls."""
        return self._default_fallback_policy

    def is_initialized(self, provider_id: str) -> bool:
        """Return whether a provider initialized successfully."""
        return provider_id in self._initialized

    def register_provider(self, provider: AIProvider) -> None:
        """Register a provider without initializing it."""
        if not isinstance(provider, AIProvider):
            raise ProviderConfigurationError("Object does not implement the AIProvider protocol.")

        provider_id = provider.provider_id
        if (
            not isinstance(provider_id, str)
            or not provider_id
            or provider_id != provider_id.strip()
        ):
            raise ProviderConfigurationError(
                "Provider ID must be a non-empty string without surrounding whitespace."
            )

        if provider_id in self._providers:
            raise ProviderConfigurationError(f"Provider '{provider_id}' is already registered.")

        capabilities = provider.capabilities
        if not isinstance(capabilities, ProviderCapabilities):
            raise ProviderConfigurationError(
                f"Provider '{provider_id}' exposes invalid capabilities."
            )

        self._providers[provider_id] = provider
        self._initialization_locks[provider_id] = asyncio.Lock()

    def get_provider(self, provider_id: str) -> AIProvider:
        """Return a registered provider."""
        try:
            return self._providers[provider_id]
        except KeyError as exc:
            raise ProviderConfigurationError(
                f"Provider '{provider_id}' is not registered."
            ) from exc

    def register_model(self, metadata: ModelMetadata) -> None:
        """Register model metadata for an existing provider."""
        if not isinstance(metadata, ModelMetadata):
            raise ProviderConfigurationError("Model registration requires ModelMetadata.")

        provider = self.get_provider(metadata.provider_id)
        key = (metadata.provider_id, metadata.model_id)

        if key in self._models:
            raise ProviderConfigurationError(
                f"Model '{metadata.model_id}' is already registered "
                f"for provider '{metadata.provider_id}'."
            )

        for capability in self._MODEL_CAPABILITIES:
            model_supports = getattr(metadata.capabilities, capability)
            provider_supports = getattr(provider.capabilities, capability)
            if model_supports and not provider_supports:
                raise ProviderConfigurationError(
                    f"Model '{metadata.model_id}' declares unsupported "
                    f"provider capability '{capability}'."
                )

        self._models[key] = metadata

    def get_model(self, provider_id: str, model_id: str) -> ModelMetadata:
        """Return metadata for a registered provider/model pair."""
        key = (provider_id, model_id)
        try:
            return self._models[key]
        except KeyError as exc:
            raise ModelNotFoundError(
                f"Model '{model_id}' is not registered for provider '{provider_id}'."
            ) from exc

    def is_model_available(self, provider_id: str, model_id: str) -> bool:
        """Return whether a registered model is currently available for selection/use."""
        key = (provider_id, model_id)
        return key in self._models and key not in self._unavailable_models

    def list_models(
        self,
        provider_id: str | None = None,
        *,
        include_unavailable: bool = False,
    ) -> tuple[ModelMetadata, ...]:
        """List registered metadata without contacting a provider."""
        if provider_id is not None:
            self.get_provider(provider_id)

        return tuple(
            metadata
            for key, metadata in self._models.items()
            if (provider_id is None or metadata.provider_id == provider_id)
            and (include_unavailable or key not in self._unavailable_models)
        )

    def _upsert_discovered_model(self, provider: AIProvider, metadata: ModelMetadata) -> None:
        """Register or refresh discovered model metadata without failing on duplicates."""
        if not isinstance(metadata, ModelMetadata):
            raise ProviderConfigurationError("Model discovery requires ModelMetadata items.")
        if metadata.provider_id != provider.provider_id:
            raise ProviderConfigurationError(
                f"Discovered model '{metadata.model_id}' reported mismatched provider_id "
                f"'{metadata.provider_id}' (expected '{provider.provider_id}')."
            )
        for capability in self._MODEL_CAPABILITIES:
            model_supports = getattr(metadata.capabilities, capability)
            provider_supports = getattr(provider.capabilities, capability)
            if model_supports and not provider_supports:
                raise ProviderConfigurationError(
                    f"Model '{metadata.model_id}' declares unsupported "
                    f"provider capability '{capability}'."
                )
        key = (metadata.provider_id, metadata.model_id)
        self._models[key] = metadata
        self._unavailable_models.discard(key)

    async def discover_models(
        self,
        *,
        provider_id: str | None = None,
        register: bool = True,
        timeout_seconds: float | None = None,
    ) -> ModelDiscoveryReport:
        """Discover models from registered provider(s) under a single monotonic deadline."""
        self._validate_timeout(timeout_seconds)
        deadline = self._compute_deadline(timeout_seconds)

        if provider_id is not None:
            provider = self.get_provider(provider_id)
            if not provider.capabilities.model_listing:
                raise UnsupportedProviderCapabilityError(
                    f"Provider '{provider_id}' does not support model listing."
                )
            targets = (provider,)
        else:
            targets = tuple(p for p in self._providers.values() if p.capabilities.model_listing)

        discovered: list[ModelMetadata] = []
        failures: list[ProviderDiscoveryFailure] = []

        for provider in targets:
            pid = provider.provider_id
            try:
                await self._run_until_deadline(
                    lambda target_pid=pid: self.initialize_provider(target_pid),
                    deadline=deadline,
                    timeout_seconds=timeout_seconds,
                    provider_id=pid,
                )
                found = await self._run_until_deadline(
                    provider.list_models,
                    deadline=deadline,
                    timeout_seconds=timeout_seconds,
                    provider_id=pid,
                )
                found_ids: set[str] = set()
                for item in found:
                    found_ids.add(item.model_id)
                    if register:
                        self._upsert_discovered_model(provider, item)
                    discovered.append(item)
                if register:
                    for reg_pid, reg_mid in tuple(self._models):
                        if reg_pid == pid and reg_mid not in found_ids:
                            self._unavailable_models.add((reg_pid, reg_mid))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.append(
                    ProviderDiscoveryFailure(
                        provider_id=pid,
                        error_type=type(exc).__name__,
                        message=_redact_error_text(str(exc) or type(exc).__name__),
                    )
                )

        registered = self.list_models(provider_id)
        return ModelDiscoveryReport(
            models=registered,
            discovered_models=tuple(discovered),
            failures=tuple(failures),
        )

    def select_model(self, provider_id: str, model_id: str) -> ModelMetadata:
        """Select an available registered model without initializing its provider."""
        metadata = self.get_model(provider_id, model_id)
        if (provider_id, model_id) in self._unavailable_models:
            raise ModelNotFoundError(
                f"Model '{model_id}' for provider '{provider_id}' is currently unavailable."
            )
        self._selected_model = (provider_id, model_id)
        return metadata

    def set_default_model(self, provider_id: str, model_id: str) -> ModelMetadata:
        """Configure the default model without initializing its provider."""
        metadata = self.get_model(provider_id, model_id)
        self._default_model = (provider_id, model_id)
        return metadata

    def select_default_model(self) -> ModelMetadata:
        """Select the configured default model."""
        if self._default_model is None:
            raise ProviderConfigurationError("No default model has been configured.")
        provider_id, model_id = self._default_model
        return self.select_model(provider_id, model_id)

    async def initialize_provider(self, provider_id: str) -> None:
        """Explicitly initialize a provider; concurrent calls are coalesced."""
        provider = self.get_provider(provider_id)
        lock = self._initialization_locks[provider_id]

        async with lock:
            if provider_id in self._initialized:
                return

            try:
                await provider.initialize()
            except asyncio.CancelledError:
                raise
            except AIProviderError:
                raise
            except Exception as exc:
                raise ProviderUnavailableError(
                    f"Provider '{provider_id}' failed to initialize."
                ) from exc

            self._initialized.add(provider_id)

    async def initialize_selected_provider(self) -> None:
        """Explicitly initialize the provider for the selected model."""
        if self._selected_model is None:
            raise ProviderConfigurationError("No model has been selected.")
        provider_id, _ = self._selected_model
        await self.initialize_provider(provider_id)

    def _resolve_target_provider(self, provider_id: str | None) -> str:
        """Resolve an explicit provider ID or fall back to the selected model's provider."""
        if provider_id is not None:
            self.get_provider(provider_id)
            return provider_id
        if self._selected_model is None:
            raise ProviderConfigurationError(
                "No provider_id was supplied and no model has been selected."
            )
        return self._selected_model[0]

    def _validate_capability(
        self,
        provider_id: str,
        model_id: str,
        capability: str,
    ) -> tuple[AIProvider, ModelMetadata]:
        """Verify that both the registered provider and model support a capability."""
        provider = self.get_provider(provider_id)
        metadata = self.get_model(provider_id, model_id)
        if (provider_id, model_id) in self._unavailable_models:
            raise ModelNotFoundError(
                f"Model '{model_id}' for provider '{provider_id}' is currently unavailable."
            )

        if not getattr(provider.capabilities, capability) or not getattr(
            metadata.capabilities,
            capability,
        ):
            raise UnsupportedProviderCapabilityError(
                f"Model '{provider_id}:{model_id}' does not support '{capability}'."
            )
        return provider, metadata

    def _build_execution_plan(
        self,
        primary_provider_id: str,
        primary_model_id: str,
        capability: str,
        fallback_policy: FallbackPolicy,
    ) -> tuple[tuple[AIProvider, str], ...]:
        """Build the validated primary + explicit fallback execution sequence."""
        primary_provider, _ = self._validate_capability(
            primary_provider_id,
            primary_model_id,
            capability,
        )
        plan: list[tuple[AIProvider, str]] = [(primary_provider, primary_model_id)]

        if not fallback_policy.enabled:
            return tuple(plan)

        for target in fallback_policy.targets:
            if (target.provider_id, target.model_id) == (primary_provider_id, primary_model_id):
                continue
            if (
                target.provider_id != primary_provider_id
                and not fallback_policy.allow_cross_provider
            ):
                raise ProviderConfigurationError(
                    f"Cross-provider fallback to '{target.provider_id}:{target.model_id}' "
                    "is blocked unless allow_cross_provider=True."
                )
            fallback_provider, _ = self._validate_capability(
                target.provider_id,
                target.model_id,
                capability,
            )
            plan.append((fallback_provider, target.model_id))

        return tuple(plan)

    @staticmethod
    def _validate_timeout(timeout_seconds: float | None) -> None:
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ProviderConfigurationError("timeout_seconds must be positive.")

    def _compute_deadline(self, timeout_seconds: float | None) -> float | None:
        if timeout_seconds is None:
            return None
        return self._clock() + timeout_seconds

    def _remaining_seconds(
        self,
        *,
        deadline: float | None,
        timeout_seconds: float | None,
        provider_id: str,
    ) -> float | None:
        if deadline is None:
            return None
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise ProviderTimeoutError(
                f"Provider '{provider_id}' exceeded overall timeout budget of {timeout_seconds}s."
            )
        return remaining

    async def _run_until_deadline(
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        deadline: float | None,
        timeout_seconds: float | None,
        provider_id: str,
    ) -> T:
        """Execute an async provider step within the remaining monotonic deadline."""
        remaining = self._remaining_seconds(
            deadline=deadline,
            timeout_seconds=timeout_seconds,
            provider_id=provider_id,
        )
        try:
            if remaining is None:
                return await operation()
            async with asyncio.timeout(remaining):
                return await operation()
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            raise ProviderTimeoutError(
                f"Provider '{provider_id}' exceeded overall timeout budget of {timeout_seconds}s."
            ) from exc

    async def _sleep_until_deadline(
        self,
        delay: float,
        *,
        deadline: float | None,
        timeout_seconds: float | None,
        provider_id: str,
    ) -> None:
        """Sleep for retry backoff only if it fits within the overall monotonic deadline."""
        remaining = self._remaining_seconds(
            deadline=deadline,
            timeout_seconds=timeout_seconds,
            provider_id=provider_id,
        )
        if delay <= 0:
            return
        if remaining is not None and delay >= remaining:
            raise ProviderTimeoutError(
                f"Provider '{provider_id}' exceeded overall timeout budget of "
                f"{timeout_seconds}s during retry backoff."
            )
        if remaining is None:
            await self._sleep(delay)
            return
        try:
            async with asyncio.timeout(remaining):
                await self._sleep(delay)
        except TimeoutError as exc:
            raise ProviderTimeoutError(
                f"Provider '{provider_id}' exceeded overall timeout budget of {timeout_seconds}s."
            ) from exc

    async def _execute_with_resilience(
        self,
        plan: tuple[tuple[AIProvider, str], ...],
        retry_policy: RetryPolicy,
        timeout_seconds: float | None,
        invoke: Callable[[AIProvider, str], Awaitable[T]],
    ) -> T:
        """Run across primary and fallback targets under ONE overall monotonic deadline."""
        last_error: AIProviderError | None = None
        deadline = self._compute_deadline(timeout_seconds)

        for target_index, (provider, model_id) in enumerate(plan):
            for attempt in range(1, retry_policy.max_attempts + 1):
                try:
                    await self._run_until_deadline(
                        lambda pid=provider.provider_id: self.initialize_provider(pid),
                        deadline=deadline,
                        timeout_seconds=timeout_seconds,
                        provider_id=provider.provider_id,
                    )
                    return await self._run_until_deadline(
                        lambda p=provider, m=model_id: invoke(p, m),
                        deadline=deadline,
                        timeout_seconds=timeout_seconds,
                        provider_id=provider.provider_id,
                    )
                except asyncio.CancelledError:
                    raise
                except AIProviderError as exc:
                    if not is_transient_provider_error(exc):
                        raise
                    last_error = exc
                    if deadline is not None and (deadline - self._clock()) <= 0:
                        raise ProviderTimeoutError(
                            f"Provider '{provider.provider_id}' exceeded overall timeout "
                            f"budget of {timeout_seconds}s."
                        ) from exc
                    if attempt < retry_policy.max_attempts:
                        delay = retry_policy.delay_for_retry(attempt)
                        await self._sleep_until_deadline(
                            delay,
                            deadline=deadline,
                            timeout_seconds=timeout_seconds,
                            provider_id=provider.provider_id,
                        )
                        continue
                    # Exhausted retries for this target; advance to fallback if budget remains.
                    if target_index < len(plan) - 1:
                        break
                    raise

        if last_error is None:  # pragma: no cover
            raise AIProviderError("Provider execution failed without an error detail.")
        raise last_error

    async def generate(
        self,
        request: GenerationRequest,
        *,
        provider_id: str | None = None,
        retry_policy: RetryPolicy | None = None,
        fallback_policy: FallbackPolicy | None = None,
        timeout_seconds: float | None = None,
    ) -> GenerationResponse:
        """Execute text generation with bounded retries and optional safe fallback."""
        self._validate_timeout(timeout_seconds)
        resolved_provider_id = self._resolve_target_provider(provider_id)
        active_retry = retry_policy or self._default_retry_policy
        active_fallback = fallback_policy or self._default_fallback_policy
        plan = self._build_execution_plan(
            resolved_provider_id,
            request.model_id,
            "text_generation",
            active_fallback,
        )

        async def _call(provider: AIProvider, model_id: str) -> GenerationResponse:
            scoped_request = (
                request
                if model_id == request.model_id
                else request.model_copy(update={"model_id": model_id})
            )
            return await provider.generate(scoped_request)

        return await self._execute_with_resilience(
            plan,
            active_retry,
            timeout_seconds,
            _call,
        )

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
        *,
        provider_id: str | None = None,
        retry_policy: RetryPolicy | None = None,
        fallback_policy: FallbackPolicy | None = None,
        timeout_seconds: float | None = None,
    ) -> StructuredGenerationResponse:
        """Execute structured generation with bounded retries and optional safe fallback."""
        self._validate_timeout(timeout_seconds)
        resolved_provider_id = self._resolve_target_provider(provider_id)
        active_retry = retry_policy or self._default_retry_policy
        active_fallback = fallback_policy or self._default_fallback_policy
        plan = self._build_execution_plan(
            resolved_provider_id,
            request.model_id,
            "structured_output",
            active_fallback,
        )

        async def _call(provider: AIProvider, model_id: str) -> StructuredGenerationResponse:
            scoped_request = (
                request
                if model_id == request.model_id
                else request.model_copy(update={"model_id": model_id})
            )
            return await provider.generate_structured(scoped_request)

        return await self._execute_with_resilience(
            plan,
            active_retry,
            timeout_seconds,
            _call,
        )

    def stream(
        self,
        request: GenerationRequest,
        *,
        provider_id: str | None = None,
        retry_policy: RetryPolicy | None = None,
        fallback_policy: FallbackPolicy | None = None,
        timeout_seconds: float | None = None,
    ) -> AsyncIterator[StreamingChunk]:
        """Stream response chunks; retries/fallback apply only before the first chunk."""
        self._validate_timeout(timeout_seconds)
        resolved_provider_id = self._resolve_target_provider(provider_id)
        active_retry = retry_policy or self._default_retry_policy
        active_fallback = fallback_policy or self._default_fallback_policy
        plan = self._build_execution_plan(
            resolved_provider_id,
            request.model_id,
            "streaming",
            active_fallback,
        )
        return self._stream_with_resilience(
            request,
            plan,
            active_retry,
            timeout_seconds,
        )

    async def _stream_with_resilience(
        self,
        request: GenerationRequest,
        plan: tuple[tuple[AIProvider, str], ...],
        retry_policy: RetryPolicy,
        timeout_seconds: float | None,
    ) -> AsyncIterator[StreamingChunk]:
        """Yield streamed chunks under ONE overall deadline; never retry after chunk 0."""
        last_error: AIProviderError | None = None
        deadline = self._compute_deadline(timeout_seconds)

        for target_index, (provider, model_id) in enumerate(plan):
            scoped_request = (
                request
                if model_id == request.model_id
                else request.model_copy(update={"model_id": model_id})
            )
            for attempt in range(1, retry_policy.max_attempts + 1):
                yielded_any = False
                iterator: AsyncIterator[StreamingChunk] | None = None
                try:
                    await self._run_until_deadline(
                        lambda pid=provider.provider_id: self.initialize_provider(pid),
                        deadline=deadline,
                        timeout_seconds=timeout_seconds,
                        provider_id=provider.provider_id,
                    )
                    remaining = self._remaining_seconds(
                        deadline=deadline,
                        timeout_seconds=timeout_seconds,
                        provider_id=provider.provider_id,
                    )
                    iterator = provider.stream(scoped_request)

                    if remaining is None:
                        async for chunk in iterator:
                            yielded_any = True
                            yield chunk
                    else:
                        while True:
                            step_remaining = self._remaining_seconds(
                                deadline=deadline,
                                timeout_seconds=timeout_seconds,
                                provider_id=provider.provider_id,
                            )
                            try:
                                if step_remaining is None:
                                    chunk = await anext(iterator)
                                else:
                                    async with asyncio.timeout(step_remaining):
                                        chunk = await anext(iterator)
                            except StopAsyncIteration:
                                break
                            self._remaining_seconds(
                                deadline=deadline,
                                timeout_seconds=timeout_seconds,
                                provider_id=provider.provider_id,
                            )
                            yielded_any = True
                            yield chunk
                    return
                except asyncio.CancelledError:
                    raise
                except TimeoutError as exc:
                    timeout_error = ProviderTimeoutError(
                        f"Provider '{provider.provider_id}' exceeded overall timeout "
                        f"budget of {timeout_seconds}s."
                    )
                    if yielded_any or (deadline is not None and (deadline - self._clock()) <= 0):
                        raise timeout_error from exc
                    last_error = timeout_error
                    if attempt < retry_policy.max_attempts:
                        delay = retry_policy.delay_for_retry(attempt)
                        await self._sleep_until_deadline(
                            delay,
                            deadline=deadline,
                            timeout_seconds=timeout_seconds,
                            provider_id=provider.provider_id,
                        )
                        continue
                    if target_index < len(plan) - 1:
                        break
                    raise timeout_error from exc
                except AIProviderError as exc:
                    if yielded_any or not is_transient_provider_error(exc):
                        raise
                    last_error = exc
                    if deadline is not None and (deadline - self._clock()) <= 0:
                        raise ProviderTimeoutError(
                            f"Provider '{provider.provider_id}' exceeded overall timeout "
                            f"budget of {timeout_seconds}s."
                        ) from exc
                    if attempt < retry_policy.max_attempts:
                        delay = retry_policy.delay_for_retry(attempt)
                        await self._sleep_until_deadline(
                            delay,
                            deadline=deadline,
                            timeout_seconds=timeout_seconds,
                            provider_id=provider.provider_id,
                        )
                        continue
                    if target_index < len(plan) - 1:
                        break
                    raise
                finally:
                    aclose = getattr(iterator, "aclose", None)
                    if callable(aclose):
                        try:
                            async with asyncio.timeout(1.0):
                                await aclose()
                        except BaseException as close_exc:
                            if isinstance(close_exc, (KeyboardInterrupt, SystemExit)):
                                raise

        if last_error is None:  # pragma: no cover
            raise AIProviderError("Provider execution failed without an error detail.")
        raise last_error

    async def unload_provider(self, provider_id: str, model_id: str | None = None) -> None:
        """Unload model(s) from an initialized provider when supported."""
        provider = self.get_provider(provider_id)
        if not provider.capabilities.model_unloading:
            raise UnsupportedProviderCapabilityError(
                f"Provider '{provider_id}' does not support model unloading."
            )
        if provider_id not in self._initialized:
            return
        await provider.unload(model_id)

    async def close_provider(self, provider_id: str) -> None:
        """Close one registered provider and clear its initialized state."""
        provider = self.get_provider(provider_id)
        lock = self._initialization_locks[provider_id]

        async with lock:
            try:
                await provider.close()
            finally:
                self._initialized.discard(provider_id)

    async def close_all(self) -> None:
        """Close all registered providers, reporting aggregated errors without skipping cleanup."""
        failures: list[tuple[str, Exception]] = []

        for provider_id in reversed(self.provider_ids):
            try:
                await self.close_provider(provider_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                failures.append((provider_id, exc))

        if failures:
            details = "; ".join(f"{pid}: {err}" for pid, err in failures)
            raise ProviderUnavailableError(
                f"Failed to close {len(failures)} AI provider(s): {details}"
            )

    @property
    def name(self) -> str:
        """Return the unique application lifecycle component name."""
        return "ai_provider_manager"

    async def start(self) -> None:
        """Participate in application startup without eagerly initializing providers."""
        return None

    async def stop(self) -> None:
        """Shut down all registered AI providers during application shutdown."""
        await self.close_all()
