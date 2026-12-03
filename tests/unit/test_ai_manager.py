"""Tests for provider registration, model selection, and initialization."""

import asyncio

import pytest

from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationRequest,
    GenerationResponse,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
)
from aura.ai.exceptions import (
    ModelNotFoundError,
    ProviderConfigurationError,
    ProviderUnavailableError,
)
from aura.ai.manager import AIProviderManager


class FakeProvider:
    """Minimal structural provider used by manager tests."""

    provider_id = "fake"
    capabilities = ProviderCapabilities(
        text_generation=True,
        streaming=True,
        structured_output=True,
    )

    def __init__(self) -> None:
        self.initialize_calls = 0
        self.initialization_delay = 0.0
        self.initialization_error: Exception | None = None

    async def initialize(self) -> None:
        self.initialize_calls += 1
        if self.initialization_delay:
            await asyncio.sleep(self.initialization_delay)
        if self.initialization_error is not None:
            raise self.initialization_error

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        return ()

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        raise NotImplementedError

    def stream(self, request: GenerationRequest):
        async def iterator():
            yield StreamingChunk(
                provider_id=self.provider_id,
                model_id=request.model_id,
                index=0,
                delta="test",
            )

        return iterator()

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        raise NotImplementedError

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


def make_metadata(
    provider_id: str = "fake",
    model_id: str = "test-model",
    capabilities: ProviderCapabilities | None = None,
) -> ModelMetadata:
    return ModelMetadata(
        provider_id=provider_id,
        model_id=model_id,
        display_name=model_id,
        capabilities=capabilities or ProviderCapabilities(),
    )


def setup_manager() -> tuple[AIProviderManager, FakeProvider]:
    manager = AIProviderManager()
    provider = FakeProvider()
    manager.register_provider(provider)
    return manager, provider


def test_registration_does_not_initialize_provider() -> None:
    manager, provider = setup_manager()
    assert manager.provider_ids == ("fake",)
    assert provider.initialize_calls == 0
    assert not manager.is_initialized("fake")


def test_duplicate_provider_registration_is_rejected() -> None:
    manager, provider = setup_manager()
    with pytest.raises(ProviderConfigurationError):
        manager.register_provider(provider)


def test_unknown_provider_is_rejected() -> None:
    manager = AIProviderManager()
    with pytest.raises(ProviderConfigurationError):
        manager.get_provider("missing")


def test_model_registration_requires_existing_provider() -> None:
    manager = AIProviderManager()
    with pytest.raises(ProviderConfigurationError):
        manager.register_model(make_metadata(provider_id="missing"))


def test_register_and_list_model_metadata() -> None:
    manager, _ = setup_manager()
    metadata = make_metadata()
    manager.register_model(metadata)
    assert manager.get_model("fake", "test-model") == metadata
    assert manager.list_models() == (metadata,)
    assert manager.list_models("fake") == (metadata,)


def test_duplicate_model_registration_is_rejected() -> None:
    manager, _ = setup_manager()
    metadata = make_metadata()
    manager.register_model(metadata)
    with pytest.raises(ProviderConfigurationError):
        manager.register_model(metadata)


def test_model_selection_does_not_initialize_provider() -> None:
    manager, provider = setup_manager()
    metadata = make_metadata()
    manager.register_model(metadata)
    assert manager.select_model("fake", "test-model") == metadata
    assert manager.selected_model == metadata
    assert provider.initialize_calls == 0


def test_unknown_model_selection_is_rejected() -> None:
    manager, _ = setup_manager()
    with pytest.raises(ModelNotFoundError):
        manager.select_model("fake", "missing")


def test_default_model_can_be_configured_and_selected() -> None:
    manager, provider = setup_manager()
    metadata = make_metadata()
    manager.register_model(metadata)
    manager.set_default_model("fake", "test-model")
    assert manager.default_model == metadata
    assert manager.select_default_model() == metadata
    assert manager.selected_model == metadata
    assert provider.initialize_calls == 0


def test_select_default_requires_configuration() -> None:
    manager = AIProviderManager()
    with pytest.raises(ProviderConfigurationError):
        manager.select_default_model()


def test_model_cannot_claim_unsupported_provider_capability() -> None:
    manager = AIProviderManager()
    provider = FakeProvider()
    provider.capabilities = ProviderCapabilities(
        text_generation=True,
        streaming=False,
    )
    manager.register_provider(provider)
    metadata = make_metadata(capabilities=ProviderCapabilities(streaming=True))
    with pytest.raises(ProviderConfigurationError):
        manager.register_model(metadata)


def test_provider_with_invalid_capabilities_is_rejected() -> None:
    manager = AIProviderManager()
    provider = FakeProvider()
    provider.capabilities = object()

    with pytest.raises(ProviderConfigurationError, match="invalid capabilities"):
        manager.register_provider(provider)


def test_malformed_provider_implementation_is_rejected() -> None:
    class MalformedProvider:
        provider_id = "malformed"
        capabilities = ProviderCapabilities()

    manager = AIProviderManager()
    with pytest.raises(ProviderConfigurationError, match="does not implement"):
        manager.register_provider(MalformedProvider())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_cancellation_during_initialization_propagates_and_allows_retry() -> None:
    manager, provider = setup_manager()
    provider.initialization_delay = 60

    initialization = asyncio.create_task(manager.initialize_provider("fake"))
    await asyncio.sleep(0)
    initialization.cancel()

    with pytest.raises(asyncio.CancelledError):
        await initialization

    assert not manager.is_initialized("fake")
    assert provider.initialize_calls == 1

    provider.initialization_delay = 0
    await manager.initialize_provider("fake")

    assert manager.is_initialized("fake")
    assert provider.initialize_calls == 2


@pytest.mark.asyncio
async def test_explicit_initialization_runs_once() -> None:
    manager, provider = setup_manager()
    await manager.initialize_provider("fake")
    await manager.initialize_provider("fake")
    assert provider.initialize_calls == 1
    assert manager.is_initialized("fake")


@pytest.mark.asyncio
async def test_concurrent_initialization_runs_once() -> None:
    manager, provider = setup_manager()
    provider.initialization_delay = 0.02
    await asyncio.gather(
        manager.initialize_provider("fake"),
        manager.initialize_provider("fake"),
        manager.initialize_provider("fake"),
    )
    assert provider.initialize_calls == 1
    assert manager.is_initialized("fake")


@pytest.mark.asyncio
async def test_failed_initialization_can_be_retried() -> None:
    manager, provider = setup_manager()
    provider.initialization_error = RuntimeError("runtime unavailable")
    with pytest.raises(ProviderUnavailableError):
        await manager.initialize_provider("fake")
    assert not manager.is_initialized("fake")

    provider.initialization_error = None
    await manager.initialize_provider("fake")
    assert manager.is_initialized("fake")
    assert provider.initialize_calls == 2


@pytest.mark.asyncio
async def test_provider_error_is_preserved() -> None:
    from aura.ai.exceptions import ProviderConfigurationError

    manager, provider = setup_manager()
    provider.initialization_error = ProviderConfigurationError("invalid setup")
    with pytest.raises(ProviderConfigurationError):
        await manager.initialize_provider("fake")
    assert not manager.is_initialized("fake")


@pytest.mark.asyncio
async def test_initialize_selected_provider_requires_selection() -> None:
    manager, _ = setup_manager()
    with pytest.raises(ProviderConfigurationError):
        await manager.initialize_selected_provider()


@pytest.mark.asyncio
async def test_initialize_selected_provider_initializes_selected_provider() -> None:
    manager, provider = setup_manager()
    manager.register_model(make_metadata())
    manager.select_model("fake", "test-model")
    await manager.initialize_selected_provider()
    assert provider.initialize_calls == 1
    assert manager.is_initialized("fake")
