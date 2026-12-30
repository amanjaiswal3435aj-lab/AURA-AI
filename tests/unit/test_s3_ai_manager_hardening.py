"""Section 3.1-3.3 hardening tests: discovery, monotonic deadlines, stream cancellation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationRequest,
    GenerationResponse,
    Message,
    MessageRole,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
)
from aura.ai.exceptions import (
    ModelNotFoundError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from aura.ai.manager import AIProviderManager
from aura.ai.resilience import FallbackPolicy, FallbackTarget, RetryPolicy
from aura.ui.widgets.model_selector import (
    ModelSelectorBar,
    fetch_available_models_with_status,
)


def _ensure_qt_app() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication([])


def _make_request(model_id: str = "m1") -> GenerationRequest:
    return GenerationRequest(
        model_id=model_id,
        messages=(Message(role=MessageRole.USER, content="hello"),),
    )


class _StubProvider:
    def __init__(
        self,
        provider_id: str,
        *,
        models: tuple[ModelMetadata, ...] = (),
        offline_error: Exception | None = None,
        init_delay: float = 0.0,
        stream_factory: Any = None,
        generate_fn: Any = None,
    ) -> None:
        self._provider_id = provider_id
        self._models = list(models)
        self.offline_error = offline_error
        self.init_delay = init_delay
        self._stream_factory = stream_factory
        self._generate_fn = generate_fn
        self.initialized = False
        self.closed = False
        self.stream_closed = False

    @property
    def provider_id(self) -> str:
        return self._provider_id

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            streaming=True,
            structured_output=True,
            model_listing=True,
        )

    async def initialize(self) -> None:
        if self.init_delay > 0:
            await asyncio.sleep(self.init_delay)
        if self.offline_error is not None:
            raise self.offline_error
        self.initialized = True

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        if self.offline_error is not None:
            raise self.offline_error
        return tuple(self._models)

    async def health_check(self) -> Any:
        return None

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        if self._generate_fn is not None:
            return await self._generate_fn(request)
        return GenerationResponse(
            provider_id=self._provider_id,
            model_id=request.model_id,
            content="ok",
        )

    async def generate_structured(
        self, request: StructuredGenerationRequest
    ) -> StructuredGenerationResponse:
        return StructuredGenerationResponse(
            provider_id=self._provider_id,
            model_id=request.model_id,
            data={},
            raw_text="{}",
        )

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        if self._stream_factory is not None:
            return self._stream_factory(self, request)
        return self._default_stream(request)

    async def _default_stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        try:
            yield StreamingChunk(
                provider_id=self._provider_id,
                model_id=request.model_id,
                index=0,
                delta="ok",
                is_final=True,
                finish_reason="stop",
            )
        finally:
            self.stream_closed = True

    async def unload_model(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        self.closed = True

    async def unload(self, model_id: str | None = None) -> None:
        return None


@pytest.mark.asyncio
async def test_s3_1_discovery_reconciles_stale_selected_model_and_surfaces_offline_error() -> None:
    _ensure_qt_app()
    m_old = ModelMetadata(
        provider_id="ollama",
        model_id="old-model",
        display_name="Old Model",
        capabilities=ProviderCapabilities(streaming=True),
    )
    m_new = ModelMetadata(
        provider_id="ollama",
        model_id="gemma3:4b",
        display_name="Gemma 3",
        capabilities=ProviderCapabilities(streaming=True),
    )
    ollama = _StubProvider("ollama", models=(m_old,))
    cloud = _StubProvider(
        "groq_cloud",
        offline_error=ProviderUnavailableError(
            "Cloud offline for key gsk_supersecretkey1234567890"
        ),
    )

    manager = AIProviderManager()
    manager.register_provider(ollama)
    manager.register_provider(cloud)

    first = await manager.discover_models(provider_id="ollama", register=True)
    assert len(first.discovered_models) == 1
    manager.select_model("ollama", "old-model")
    assert manager.is_model_available("ollama", "old-model") is True

    # Simulate model removal in Ollama + offline cloud provider on refresh
    ollama._models = [m_new]
    fetch = await fetch_available_models_with_status(manager, refresh=True, timeout_seconds=5.0)

    assert manager.is_model_available("ollama", "old-model") is False
    assert manager.is_model_available("ollama", "gemma3:4b") is True
    assert [(m.provider_id, m.model_id) for m in fetch.models] == [("ollama", "gemma3:4b")]
    assert fetch.error_message is not None
    assert "groq_cloud" in fetch.error_message
    assert "gsk_supersecretkey1234567890" not in fetch.error_message

    with pytest.raises(ModelNotFoundError):
        manager.select_model("ollama", "old-model")

    bar = ModelSelectorBar()
    bar.set_compact_mode(True)
    bar.set_models(fetch.models, selected=m_new, error_message=fetch.error_message)
    assert bar.last_error == fetch.error_message
    assert "groq_cloud" in bar.status_text
    assert "groq_cloud" in bar._combo.toolTip()


@pytest.mark.asyncio
async def test_s3_2_single_monotonic_deadline_enforced_across_stream_chunks() -> None:
    now = [100.0]

    def fake_clock() -> float:
        return now[0]

    def stream_factory(
        prov: _StubProvider, req: GenerationRequest
    ) -> AsyncIterator[StreamingChunk]:
        async def _gen() -> AsyncIterator[StreamingChunk]:
            try:
                yield StreamingChunk(
                    provider_id=prov.provider_id,
                    model_id=req.model_id,
                    index=0,
                    delta="first ",
                    is_final=False,
                )
                # Advance monotonic clock past the overall deadline before chunk 1
                now[0] += 5.0
                yield StreamingChunk(
                    provider_id=prov.provider_id,
                    model_id=req.model_id,
                    index=1,
                    delta="second",
                    is_final=True,
                )
            finally:
                prov.stream_closed = True

        return _gen()

    meta = ModelMetadata(
        provider_id="ollama",
        model_id="m1",
        display_name="M1",
        capabilities=ProviderCapabilities(streaming=True),
    )
    provider = _StubProvider("ollama", models=(meta,), stream_factory=stream_factory)
    manager = AIProviderManager(clock=fake_clock)
    manager.register_provider(provider)
    manager.register_model(meta)
    manager.select_model("ollama", "m1")

    received: list[str] = []
    with pytest.raises(ProviderTimeoutError, match="overall timeout budget"):
        async for chunk in manager.stream(
            _make_request("m1"),
            provider_id="ollama",
            timeout_seconds=2.0,
        ):
            received.append(chunk.delta)

    assert received == ["first "]
    assert provider.stream_closed is True


@pytest.mark.asyncio
async def test_s3_2_single_monotonic_deadline_across_backoff_and_fallback() -> None:
    now = [10.0]

    def fake_clock() -> float:
        return now[0]

    async def fake_sleep(delay: float) -> None:
        now[0] += delay

    attempts = {"primary": 0, "fallback": 0}

    async def fail_primary(_req: GenerationRequest) -> GenerationResponse:
        attempts["primary"] += 1
        now[0] += 0.6
        raise ProviderUnavailableError("transient primary error")

    async def run_fallback(req: GenerationRequest) -> GenerationResponse:
        attempts["fallback"] += 1
        return GenerationResponse(provider_id="ollama", model_id=req.model_id, content="fb")

    m1 = ModelMetadata(
        provider_id="ollama",
        model_id="m1",
        display_name="M1",
        capabilities=ProviderCapabilities(streaming=True),
    )
    m2 = ModelMetadata(
        provider_id="ollama",
        model_id="m2",
        display_name="M2",
        capabilities=ProviderCapabilities(streaming=True),
    )
    provider = _StubProvider("ollama", models=(m1, m2), generate_fn=fail_primary)
    manager = AIProviderManager(clock=fake_clock, sleep=fake_sleep)
    manager.register_provider(provider)
    manager.register_model(m1)
    manager.register_model(m2)
    manager.select_model("ollama", "m1")

    with pytest.raises(ProviderTimeoutError, match="overall timeout budget"):
        await manager.generate(
            _make_request("m1"),
            provider_id="ollama",
            retry_policy=RetryPolicy(max_attempts=3, initial_delay_seconds=0.5),
            fallback_policy=FallbackPolicy(
                enabled=True,
                targets=(FallbackTarget(provider_id="ollama", model_id="m2"),),
            ),
            timeout_seconds=1.0,
        )

    assert attempts["primary"] == 1
    assert attempts["fallback"] == 0
    assert run_fallback is not None


@pytest.mark.asyncio
async def test_s3_3_stream_cancellation_closes_iterator_without_dangling_tasks() -> None:
    started = asyncio.Event()
    closed = asyncio.Event()

    def stream_factory(
        prov: _StubProvider, req: GenerationRequest
    ) -> AsyncIterator[StreamingChunk]:
        async def _gen() -> AsyncIterator[StreamingChunk]:
            try:
                yield StreamingChunk(
                    provider_id=prov.provider_id,
                    model_id=req.model_id,
                    index=0,
                    delta="chunk-0",
                    is_final=False,
                )
                started.set()
                await asyncio.sleep(30.0)
            finally:
                prov.stream_closed = True
                closed.set()

        return _gen()

    meta = ModelMetadata(
        provider_id="ollama",
        model_id="m1",
        display_name="M1",
        capabilities=ProviderCapabilities(streaming=True),
    )
    provider = _StubProvider("ollama", models=(meta,), stream_factory=stream_factory)
    manager = AIProviderManager()
    manager.register_provider(provider)
    manager.register_model(meta)
    manager.select_model("ollama", "m1")

    baseline_tasks = set(asyncio.all_tasks())
    received: list[str] = []

    async def _consume() -> None:
        async for chunk in manager.stream(_make_request("m1"), provider_id="ollama"):
            received.append(chunk.delta)

    task = asyncio.create_task(_consume())
    await asyncio.wait_for(started.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await asyncio.wait_for(closed.wait(), timeout=2.0)
    assert received == ["chunk-0"]
    assert provider.stream_closed is True
    remaining_tasks = {t for t in asyncio.all_tasks() - baseline_tasks if not t.done()}
    assert remaining_tasks == set()


@pytest.mark.asyncio
async def test_s3_3_stream_teardown_error_does_not_mask_cancellation() -> None:
    class _BrokenCloseStream:
        def __init__(self) -> None:
            self.aclose_called = False
            self._emitted = False

        def __aiter__(self) -> _BrokenCloseStream:
            return self

        async def __anext__(self) -> StreamingChunk:
            if not self._emitted:
                self._emitted = True
                return StreamingChunk(
                    provider_id="ollama",
                    model_id="m1",
                    index=0,
                    delta="hi",
                    is_final=False,
                )
            await asyncio.sleep(30.0)
            raise StopAsyncIteration

        async def aclose(self) -> None:
            self.aclose_called = True
            raise RuntimeError("socket already reset")

    broken = _BrokenCloseStream()
    meta = ModelMetadata(
        provider_id="ollama",
        model_id="m1",
        display_name="M1",
        capabilities=ProviderCapabilities(streaming=True),
    )
    provider = _StubProvider(
        "ollama",
        models=(meta,),
        stream_factory=lambda _p, _r: broken,
    )
    manager = AIProviderManager()
    manager.register_provider(provider)
    manager.register_model(meta)
    manager.select_model("ollama", "m1")

    got_first = asyncio.Event()

    async def _consume() -> None:
        async for _chunk in manager.stream(_make_request("m1"), provider_id="ollama"):
            got_first.set()

    task = asyncio.create_task(_consume())
    await asyncio.wait_for(got_first.wait(), timeout=2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert broken.aclose_called is True
