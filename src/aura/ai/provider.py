"""Asynchronous provider interface; implementations own vendor-specific details."""

from collections.abc import AsyncIterator
from typing import Protocol, runtime_checkable

from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationRequest,
    GenerationResponse,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
)


@runtime_checkable
class AIProvider(Protocol):
    """Stable asynchronous interface implemented by each AI provider adapter.

    Implementations must initialize lazily: constructing or registering a provider
    must not load a model, start a runtime, or make a network request.
    """

    @property
    def provider_id(self) -> str:
        """Return a stable, provider-specific identifier."""

    @property
    def capabilities(self) -> ProviderCapabilities:
        """Return the provider's explicitly supported capabilities."""

    async def initialize(self) -> None:
        """Explicitly initialize provider resources when requested by the manager."""

    async def list_models(self) -> tuple[ModelMetadata, ...]:
        """List available models, or raise if model listing is unsupported."""

    async def generate(self, request: GenerationRequest) -> GenerationResponse:
        """Generate one complete text response."""

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        """Stream ordered response chunks; cancellation must propagate to the caller."""

    async def generate_structured(
        self,
        request: StructuredGenerationRequest,
    ) -> StructuredGenerationResponse:
        """Generate output validated against the request's Pydantic response model."""

    async def unload(self, model_id: str | None = None) -> None:
        """Release a model or provider resources when supported."""

    async def close(self) -> None:
        """Release provider-owned resources and prevent further operations."""
