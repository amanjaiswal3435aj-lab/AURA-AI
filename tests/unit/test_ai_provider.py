"""Unit tests for the AI provider interface and error contracts."""

from collections.abc import AsyncIterator

import pytest

from aura.ai.capabilities import ProviderCapabilities
from aura.ai.contracts import GenerationRequest, StreamingChunk
from aura.ai.exceptions import (
    AIProviderError,
    ModelNotFoundError,
    ProviderRateLimitError,
    UnsupportedProviderCapabilityError,
)
from aura.ai.provider import AIProvider


class MinimalProvider:
    """Small structural implementation used to verify the provider protocol."""

    provider_id = "test-provider"
    capabilities = ProviderCapabilities(streaming=True)

    async def initialize(self) -> None:
        return None

    async def list_models(self) -> tuple[()]:
        return ()

    async def generate(self, request: GenerationRequest):
        raise NotImplementedError

    def stream(self, request: GenerationRequest) -> AsyncIterator[StreamingChunk]:
        async def iterator() -> AsyncIterator[StreamingChunk]:
            yield StreamingChunk(
                provider_id=self.provider_id,
                model_id=request.model_id,
                index=0,
                delta="test",
            )

        return iterator()

    async def generate_structured(self, request):
        raise NotImplementedError

    async def unload(self, model_id: str | None = None) -> None:
        return None

    async def close(self) -> None:
        return None


def test_provider_protocol_is_structural() -> None:
    provider = MinimalProvider()

    assert isinstance(provider, AIProvider)
    assert provider.provider_id == "test-provider"


@pytest.mark.parametrize(
    "error",
    [
        AIProviderError("provider error"),
        ModelNotFoundError("missing model"),
        ProviderRateLimitError("rate limited"),
        UnsupportedProviderCapabilityError("streaming unsupported"),
    ],
)
def test_provider_errors_share_ai_error_base(error: AIProviderError) -> None:
    assert isinstance(error, AIProviderError)
    assert str(error)
