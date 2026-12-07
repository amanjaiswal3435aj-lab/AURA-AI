"""Unit tests for AIProviderManager retries, timeouts, explicit fallback, and lifecycle."""

import asyncio
from collections.abc import AsyncIterator

import pytest
from pydantic import BaseModel, ValidationError

from aura.ai import (
    AIProviderManager,
    FallbackPolicy,
    FallbackTarget,
    GenerationRequest,
    GenerationResponse,
    Message,
    MessageRole,
    ModelMetadata,
    ModelNotFoundError,
    ProviderAuthenticationError,
    ProviderCapabilities,
    ProviderConfigurationError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    RetryPolicy,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
    UnsupportedProviderCapabilityError,
)
from aura.core.lifecycle import LifecycleManager, LifecycleState


class _ReplySchema(BaseModel):
    answer: str


class _ScriptedProvider:
    """Configurable structural provider for deterministic resilience testing."""

    def __init__(
        self,
        provider_id: str,
        *,
        capabilities: ProviderCapabilities | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.capabilities = capabilities or ProviderCapabilities(
            text_generation=True,
            streaming=True,
            structured_output=True,
            model_listing=True,
            model_unloading=True,
        )
        self.initialize_calls = 0
        self.generate_outcomes: list[GenerationResponse | Exception] = []
        self.structured_outcomes: list[StructuredGenerationResponse | Exception] = []
        self.stream_outcomes: list[list[StreamingChunk | Exception]] = []
        self.generate_calls: list[str] = []
        self.structured_calls: list[str] = []
        self.stream_calls: list[str] = []
        self.unloaded_models: list[str | None] = []
        self.closed = False
        self.close_error: Exception | None = None
        self.generate_delay = 0.0

    async def initialize(self) -> None:
        self.initialize_calls += 1

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.generate_calls.append(request.model_id)
        if self.generate_delay:
            await asyncio.sleep(self.generate_delay)
        outcome = self.generate_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        self.stream_calls.append(request.model_id)
        script = self.stream_outcomes.pop(0)

        async def _iterator() -> AsyncIterator[StreamingChunk]:
            for item in script:
                if isinstance(item, Exception):
                    raise item
                yield item

        return _iterator()

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        self.structured_calls.append(request.model_id)
        outcome = self.structured_outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    async def unload(self, model_id: str | None = None) -> None:
        self.unloaded_models.append(model_id)

    async def close(self) -> None:
        self.closed = True
        if self.close_error is not None:
            raise self.close_error


def _make_request(model_id: str = "primary-model") -> GenerationRequest:
    return GenerationRequest(
        model_id=model_id,
        messages=(Message(role=MessageRole.USER, content="Hello"),),
    )


def _make_structured_request(model_id: str = "primary-model") -> StructuredGenerationRequest:
    return StructuredGenerationRequest(
        model_id=model_id,
        messages=(Message(role=MessageRole.USER, content="Hello"),),
        response_model=_ReplySchema,
    )


def _register(
    manager: AIProviderManager,
    provider: _ScriptedProvider,
    *model_ids: str,
    model_capabilities: ProviderCapabilities | None = None,
) -> None:
    manager.register_provider(provider)
    caps = model_capabilities or ProviderCapabilities(
        text_generation=provider.capabilities.text_generation,
        streaming=provider.capabilities.streaming,
        structured_output=provider.capabilities.structured_output,
    )
    for model_id in model_ids:
        manager.register_model(
            ModelMetadata(
                provider_id=provider.provider_id,
                model_id=model_id,
                capabilities=caps,
            )
        )


def test_retry_policy_backoff_is_bounded() -> None:
    policy = RetryPolicy(
        max_attempts=4,
        initial_delay_seconds=0.5,
        backoff_multiplier=2.0,
        max_delay_seconds=1.5,
    )

    assert policy.delay_for_retry(1) == 0.5
    assert policy.delay_for_retry(2) == 1.0
    assert policy.delay_for_retry(3) == 1.5

    with pytest.raises(ValidationError):
        RetryPolicy(max_attempts=0)
    with pytest.raises(ValidationError):
        RetryPolicy(max_attempts=6)


def test_fallback_policy_defaults_disabled_and_rejects_duplicates() -> None:
    policy = FallbackPolicy()
    assert policy.enabled is False
    assert policy.allow_cross_provider is False
    assert policy.targets == ()

    with pytest.raises(ValidationError):
        FallbackPolicy(
            enabled=True,
            targets=(
                FallbackTarget(provider_id="ollama", model_id="qwen2.5:3b"),
                FallbackTarget(provider_id="ollama", model_id="qwen2.5:3b"),
            ),
        )


@pytest.mark.asyncio
async def test_generate_retries_transient_errors_with_backoff() -> None:
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)

    manager = AIProviderManager(sleep=fake_sleep)
    provider = _ScriptedProvider("local")
    provider.generate_outcomes = [
        ProviderUnavailableError("temporary outage"),
        ProviderRateLimitError("busy"),
        GenerationResponse(provider_id="local", model_id="primary-model", content="ok"),
    ]
    _register(manager, provider, "primary-model")
    manager.select_model("local", "primary-model")

    policy = RetryPolicy(max_attempts=3, initial_delay_seconds=0.2, backoff_multiplier=2.0)
    response = await manager.generate(_make_request(), retry_policy=policy)

    assert response.content == "ok"
    assert provider.initialize_calls == 1
    assert provider.generate_calls == ["primary-model", "primary-model", "primary-model"]
    assert delays == [0.2, 0.4]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ProviderAuthenticationError("bad key"),
        ProviderConfigurationError("bad config"),
        ModelNotFoundError("missing"),
        ProviderResponseError("malformed"),
        UnsupportedProviderCapabilityError("unsupported"),
    ],
)
async def test_generate_does_not_retry_non_transient_errors(error: Exception) -> None:
    manager = AIProviderManager()
    provider = _ScriptedProvider("local")
    provider.generate_outcomes = [error]
    _register(manager, provider, "primary-model")

    policy = RetryPolicy(max_attempts=3, initial_delay_seconds=0.0)
    with pytest.raises(type(error)):
        await manager.generate(_make_request(), provider_id="local", retry_policy=policy)

    assert provider.generate_calls == ["primary-model"]


@pytest.mark.asyncio
async def test_generate_enforces_deadline_and_can_retry_timeout() -> None:
    manager = AIProviderManager()
    provider = _ScriptedProvider("local")
    provider.generate_delay = 0.2
    provider.generate_outcomes = [
        GenerationResponse(provider_id="local", model_id="primary-model", content="late")
    ]
    _register(manager, provider, "primary-model")

    with pytest.raises(ProviderTimeoutError):
        await manager.generate(
            _make_request(),
            provider_id="local",
            timeout_seconds=0.02,
        )

    with pytest.raises(ProviderConfigurationError):
        await manager.generate(_make_request(), provider_id="local", timeout_seconds=0.0)


@pytest.mark.asyncio
async def test_generate_same_provider_fallback_runs_only_when_explicitly_enabled() -> None:
    manager = AIProviderManager()
    provider = _ScriptedProvider("ollama")
    provider.generate_outcomes = [
        ProviderUnavailableError("7b OOM"),
        GenerationResponse(provider_id="ollama", model_id="qwen2.5:3b", content="fallback ok"),
    ]
    _register(manager, provider, "qwen2.5:7b", "qwen2.5:3b")

    fallback = FallbackPolicy(
        enabled=True,
        targets=(FallbackTarget(provider_id="ollama", model_id="qwen2.5:3b"),),
    )
    response = await manager.generate(
        _make_request("qwen2.5:7b"),
        provider_id="ollama",
        fallback_policy=fallback,
    )

    assert response.model_id == "qwen2.5:3b"
    assert response.content == "fallback ok"
    assert provider.generate_calls == ["qwen2.5:7b", "qwen2.5:3b"]


@pytest.mark.asyncio
async def test_cross_provider_fallback_is_blocked_unless_explicitly_allowed() -> None:
    manager = AIProviderManager()
    local = _ScriptedProvider("ollama")
    cloud = _ScriptedProvider("cloud")
    local.generate_outcomes = [ProviderUnavailableError("local down")]
    cloud.generate_outcomes = [
        GenerationResponse(provider_id="cloud", model_id="cloud-fast", content="from cloud")
    ]
    _register(manager, local, "qwen2.5:3b")
    _register(manager, cloud, "cloud-fast")

    blocked_policy = FallbackPolicy(
        enabled=True,
        targets=(FallbackTarget(provider_id="cloud", model_id="cloud-fast"),),
        allow_cross_provider=False,
    )
    with pytest.raises(ProviderConfigurationError, match="Cross-provider fallback"):
        await manager.generate(
            _make_request("qwen2.5:3b"),
            provider_id="ollama",
            fallback_policy=blocked_policy,
        )
    assert local.generate_calls == []
    assert cloud.generate_calls == []

    allowed_policy = FallbackPolicy(
        enabled=True,
        targets=(FallbackTarget(provider_id="cloud", model_id="cloud-fast"),),
        allow_cross_provider=True,
    )
    response = await manager.generate(
        _make_request("qwen2.5:3b"),
        provider_id="ollama",
        fallback_policy=allowed_policy,
    )
    assert response.provider_id == "cloud"
    assert response.content == "from cloud"
    assert local.generate_calls == ["qwen2.5:3b"]
    assert cloud.generate_calls == ["cloud-fast"]


@pytest.mark.asyncio
async def test_generate_structured_uses_retry_and_fallback() -> None:
    manager = AIProviderManager()
    provider = _ScriptedProvider("ollama")
    provider.structured_outcomes = [
        ProviderTimeoutError("timed out"),
        StructuredGenerationResponse(
            provider_id="ollama",
            model_id="qwen2.5:3b",
            output=_ReplySchema(answer="42"),
        ),
    ]
    _register(manager, provider, "qwen2.5:7b", "qwen2.5:3b")

    fallback = FallbackPolicy(
        enabled=True,
        targets=(FallbackTarget(provider_id="ollama", model_id="qwen2.5:3b"),),
    )
    response = await manager.generate_structured(
        _make_structured_request("qwen2.5:7b"),
        provider_id="ollama",
        fallback_policy=fallback,
    )

    assert response.output == _ReplySchema(answer="42")
    assert provider.structured_calls == ["qwen2.5:7b", "qwen2.5:3b"]


@pytest.mark.asyncio
async def test_stream_retries_before_first_chunk_and_falls_back() -> None:
    manager = AIProviderManager()
    provider = _ScriptedProvider("ollama")
    provider.stream_outcomes = [
        [ProviderUnavailableError("cold start failure")],
        [
            StreamingChunk(provider_id="ollama", model_id="qwen2.5:3b", index=0, delta="Hi"),
            StreamingChunk(
                provider_id="ollama",
                model_id="qwen2.5:3b",
                index=1,
                delta="!",
                is_final=True,
            ),
        ],
    ]
    _register(manager, provider, "qwen2.5:7b", "qwen2.5:3b")

    fallback = FallbackPolicy(
        enabled=True,
        targets=(FallbackTarget(provider_id="ollama", model_id="qwen2.5:3b"),),
    )
    chunks = [
        chunk
        async for chunk in manager.stream(
            _make_request("qwen2.5:7b"),
            provider_id="ollama",
            fallback_policy=fallback,
        )
    ]

    assert "".join(c.delta for c in chunks) == "Hi!"
    assert provider.stream_calls == ["qwen2.5:7b", "qwen2.5:3b"]


@pytest.mark.asyncio
async def test_stream_never_retries_or_falls_back_after_first_chunk_yielded() -> None:
    manager = AIProviderManager()
    provider = _ScriptedProvider("ollama")
    provider.stream_outcomes = [
        [
            StreamingChunk(provider_id="ollama", model_id="qwen2.5:7b", index=0, delta="Part"),
            ProviderUnavailableError("connection reset mid-stream"),
        ],
        [
            StreamingChunk(
                provider_id="ollama",
                model_id="qwen2.5:3b",
                index=0,
                delta="should never run",
                is_final=True,
            )
        ],
    ]
    _register(manager, provider, "qwen2.5:7b", "qwen2.5:3b")

    received: list[str] = []
    with pytest.raises(ProviderUnavailableError, match="mid-stream"):
        async for chunk in manager.stream(
            _make_request("qwen2.5:7b"),
            provider_id="ollama",
            retry_policy=RetryPolicy(max_attempts=3, initial_delay_seconds=0.0),
            fallback_policy=FallbackPolicy(
                enabled=True,
                targets=(FallbackTarget(provider_id="ollama", model_id="qwen2.5:3b"),),
            ),
        ):
            received.append(chunk.delta)

    assert received == ["Part"]
    assert provider.stream_calls == ["qwen2.5:7b"]


@pytest.mark.asyncio
async def test_capability_checks_reject_unsupported_operations() -> None:
    manager = AIProviderManager()
    provider = _ScriptedProvider(
        "basic",
        capabilities=ProviderCapabilities(
            text_generation=True,
            streaming=False,
            structured_output=False,
            model_unloading=False,
        ),
    )
    _register(manager, provider, "basic-model")

    with pytest.raises(UnsupportedProviderCapabilityError):
        manager.stream(_make_request("basic-model"), provider_id="basic")

    with pytest.raises(UnsupportedProviderCapabilityError):
        await manager.generate_structured(
            _make_structured_request("basic-model"),
            provider_id="basic",
        )

    with pytest.raises(UnsupportedProviderCapabilityError):
        await manager.unload_provider("basic")


@pytest.mark.asyncio
async def test_unload_and_close_all_release_resources_even_when_one_fails() -> None:
    manager = AIProviderManager()
    first = _ScriptedProvider("first")
    second = _ScriptedProvider("second")
    second.close_error = RuntimeError("socket close failed")
    _register(manager, first, "m1")
    _register(manager, second, "m2")

    # Unloading an uninitialized provider is a safe no-op.
    await manager.unload_provider("first", "m1")
    assert first.unloaded_models == []

    await manager.initialize_provider("first")
    await manager.initialize_provider("second")
    await manager.unload_provider("first", "m1")
    assert first.unloaded_models == ["m1"]

    with pytest.raises(ProviderUnavailableError, match="second"):
        await manager.close_all()

    assert first.closed is True
    assert second.closed is True
    assert not manager.is_initialized("first")
    assert not manager.is_initialized("second")


@pytest.mark.asyncio
async def test_ai_provider_manager_integrates_with_lifecycle_manager_lazily() -> None:
    lifecycle = LifecycleManager()
    manager = AIProviderManager()
    provider = _ScriptedProvider("ollama")
    _register(manager, provider, "qwen2.5:3b")

    lifecycle.register(manager)
    await lifecycle.start()

    assert lifecycle.state is LifecycleState.RUNNING
    # Startup must remain lazy and never initialize registered providers automatically.
    assert provider.initialize_calls == 0
    assert not manager.is_initialized("ollama")

    await manager.initialize_provider("ollama")
    assert provider.initialize_calls == 1

    await lifecycle.shutdown()
    assert lifecycle.state is LifecycleState.STOPPED
    assert provider.closed is True
    assert not manager.is_initialized("ollama")
