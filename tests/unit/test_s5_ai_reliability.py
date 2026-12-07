"""Reliability tests for S5: model discovery, monotonic deadlines, and UI error reporting."""

import asyncio
import os
from collections.abc import AsyncIterator

import pytest
from PySide6.QtWidgets import QApplication

from aura.ai import (
    AIProviderManager,
    FallbackPolicy,
    FallbackTarget,
    GenerationRequest,
    GenerationResponse,
    Message,
    MessageRole,
    ModelMetadata,
    ProviderCapabilities,
    ProviderTimeoutError,
    ProviderUnavailableError,
    RetryPolicy,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
    UnsupportedProviderCapabilityError,
)
from aura.ui.widgets.model_selector import (
    ModelSelectorBar,
    fetch_available_models_with_status,
)


def _ensure_qt_app() -> QApplication:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def _make_request(model_id: str = "primary") -> GenerationRequest:
    return GenerationRequest(
        model_id=model_id,
        messages=(Message(role=MessageRole.USER, content="hello"),),
    )


class _ControllableProvider:
    """Scripted async provider for testing discovery and end-to-end deadlines."""

    def __init__(
        self,
        provider_id: str,
        *,
        capabilities: ProviderCapabilities | None = None,
        models: tuple[ModelMetadata, ...] = (),
        init_error: Exception | None = None,
        list_error: Exception | None = None,
        init_delay: float = 0.0,
        list_delay: float = 0.0,
        generate_delay: float = 0.0,
    ) -> None:
        self._provider_id = provider_id
        self._capabilities = capabilities or ProviderCapabilities(
            text_generation=True,
            streaming=True,
            structured_output=False,
            model_listing=True,
            model_unloading=False,
        )
        self._models = models
        self._init_error = init_error
        self._list_error = list_error
        self.init_delay = init_delay
        self.list_delay = list_delay
        self.generate_delay = generate_delay
        self.generate_outcomes: list[GenerationResponse | Exception] = []
        self.generate_calls: list[str] = []
        self.stream_delays: list[float] = []
        self.initialize_calls = 0

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def capabilities(self) -> ProviderCapabilities:
        return self._capabilities

    async def initialize(self) -> None:
        self.initialize_calls += 1
        if self.init_delay > 0:
            await asyncio.sleep(self.init_delay)
        if self._init_error is not None:
            raise self._init_error

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        if self.list_delay > 0:
            await asyncio.sleep(self.list_delay)
        if self._list_error is not None:
            raise self._list_error
        return self._models

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        self.generate_calls.append(request.model_id)
        if self.generate_delay > 0:
            await asyncio.sleep(self.generate_delay)
        if self.generate_outcomes:
            outcome = self.generate_outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return GenerationResponse(
            provider_id=self._provider_id,
            model_id=request.model_id,
            content="ok",
        )

    async def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        for idx, delay in enumerate(self.stream_delays):
            if delay > 0:
                await asyncio.sleep(delay)
            yield StreamingChunk(
                provider_id=self._provider_id,
                model_id=request.model_id,
                delta=f"tok-{idx}",
                index=idx,
                is_final=(idx == len(self.stream_delays) - 1),
            )

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        raise NotImplementedError

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


@pytest.mark.asyncio
async def test_discover_models_registers_idempotently_and_reports_provider_failures() -> None:
    manager = AIProviderManager()
    caps = ProviderCapabilities(text_generation=True, streaming=True, model_listing=True)

    healthy = _ControllableProvider(
        "ollama",
        capabilities=caps,
        models=(
            ModelMetadata(provider_id="ollama", model_id="qwen2.5:3b", capabilities=caps),
            ModelMetadata(provider_id="ollama", model_id="llama3.2:3b", capabilities=caps),
        ),
    )
    secret_key = "sk-" + "LeakCheckSecretToken123456"
    offline = _ControllableProvider(
        "cloud_offline",
        capabilities=caps,
        init_error=ProviderUnavailableError(f"Connection refused with {secret_key}"),
    )
    no_listing = _ControllableProvider(
        "static_only",
        capabilities=ProviderCapabilities(text_generation=True, model_listing=False),
    )

    manager.register_provider(healthy)
    manager.register_provider(offline)
    manager.register_provider(no_listing)

    report = await manager.discover_models(register=True, timeout_seconds=2.0)
    assert [m.model_id for m in report.discovered_models] == ["qwen2.5:3b", "llama3.2:3b"]
    assert len(manager.list_models("ollama")) == 2
    assert report.has_failures is True
    assert len(report.failures) == 1
    assert report.failures[0].provider_id == "cloud_offline"
    assert secret_key not in report.failures[0].message
    assert "[REDACTED]" in report.failures[0].message

    # Calling discover_models a second time is idempotent (no duplicate registration error).
    report2 = await manager.discover_models(provider_id="ollama", register=True)
    assert report2.has_failures is False
    assert len(report2.models) == 2

    # Explicitly targeting a provider without model_listing capability fails cleanly.
    with pytest.raises(UnsupportedProviderCapabilityError):
        await manager.discover_models(provider_id="static_only")


@pytest.mark.asyncio
async def test_monotonic_overall_deadline_bounds_init_retries_sleep_fallback_and_stream() -> None:
    caps = ProviderCapabilities(text_generation=True, streaming=True, model_listing=True)

    # 1. Slow initialize() + retry backoff must share ONE overall deadline (never reset per try).
    manager = AIProviderManager()
    slow_init_provider = _ControllableProvider(
        "slow_init",
        capabilities=caps,
        init_delay=0.08,
    )
    slow_init_provider.generate_outcomes = [
        ProviderUnavailableError("transient"),
        GenerationResponse(provider_id="slow_init", model_id="primary", content="late"),
    ]
    manager.register_provider(slow_init_provider)
    manager.register_model(
        ModelMetadata(provider_id="slow_init", model_id="primary", capabilities=caps)
    )

    # Total budget 0.12s: init uses ~0.08s, retry backoff 0.10s exceeds remaining ~0.04s -> timeout!
    with pytest.raises(ProviderTimeoutError, match="overall timeout budget|exceeded"):
        await manager.generate(
            _make_request("primary"),
            provider_id="slow_init",
            retry_policy=RetryPolicy(max_attempts=3, initial_delay_seconds=0.10),
            timeout_seconds=0.12,
        )
    assert slow_init_provider.generate_calls == ["primary"]

    # 2. Primary + fallback share ONE overall deadline instead of getting separate full timeouts.
    fb_manager = AIProviderManager()
    primary = _ControllableProvider("p1", capabilities=caps, generate_delay=0.07)
    primary.generate_outcomes = [ProviderUnavailableError("p1 busy")]
    fallback = _ControllableProvider("p2", capabilities=caps, generate_delay=0.08)
    fb_manager.register_provider(primary)
    fb_manager.register_provider(fallback)
    fb_manager.register_model(ModelMetadata(provider_id="p1", model_id="m1", capabilities=caps))
    fb_manager.register_model(ModelMetadata(provider_id="p2", model_id="m2", capabilities=caps))

    with pytest.raises(ProviderTimeoutError):
        await fb_manager.generate(
            _make_request("m1"),
            provider_id="p1",
            retry_policy=RetryPolicy(max_attempts=1, initial_delay_seconds=0.0),
            fallback_policy=FallbackPolicy(
                enabled=True,
                allow_cross_provider=True,
                targets=(FallbackTarget(provider_id="p2", model_id="m2"),),
            ),
            timeout_seconds=0.10,
        )

    # 3. Streaming enforces overall monotonic deadline across chunks.
    stream_manager = AIProviderManager()
    streamer = _ControllableProvider("streamer", capabilities=caps)
    streamer.stream_delays = [0.05, 0.09]
    stream_manager.register_provider(streamer)
    stream_manager.register_model(
        ModelMetadata(provider_id="streamer", model_id="m1", capabilities=caps)
    )

    received: list[str] = []
    with pytest.raises(ProviderTimeoutError):
        async for chunk in stream_manager.stream(
            _make_request("m1"),
            provider_id="streamer",
            timeout_seconds=0.09,
        ):
            received.append(chunk.delta)
    assert received == ["tok-0"]

    # 4. discover_models honors timeout_seconds and reports ProviderTimeoutError cleanly.
    hang_manager = AIProviderManager()
    hanging = _ControllableProvider("hanging", capabilities=caps, list_delay=0.25)
    hang_manager.register_provider(hanging)
    disc_report = await hang_manager.discover_models(timeout_seconds=0.04)
    assert disc_report.has_failures is True
    assert disc_report.failures[0].provider_id == "hanging"
    assert disc_report.failures[0].error_type == "ProviderTimeoutError"


@pytest.mark.asyncio
async def test_model_selector_surfaces_discovery_errors_visibly() -> None:
    _ensure_qt_app()
    manager = AIProviderManager()
    caps = ProviderCapabilities(text_generation=True, streaming=True, model_listing=True)
    offline = _ControllableProvider(
        "ollama",
        capabilities=caps,
        init_error=ProviderUnavailableError("Ollama daemon is not running on 127.0.0.1:11434"),
    )
    manager.register_provider(offline)

    result = await fetch_available_models_with_status(manager, refresh=True, timeout_seconds=1.0)
    assert result.models == ()
    assert len(result.failures) == 1
    assert result.error_message is not None
    assert "Ollama daemon is not running" in result.error_message

    bar = ModelSelectorBar()
    bar.set_models(result.models, selected=None, error_message=result.error_message)
    assert bar.selected_model_key is None
    assert bar.last_error == result.error_message
    assert "Provider issue:" in bar.status_text
    assert "Ollama daemon is not running" in bar._status_pill.toolTip()
