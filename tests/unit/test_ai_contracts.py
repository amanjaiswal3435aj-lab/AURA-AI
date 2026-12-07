"""Unit tests for provider-neutral AI contracts."""

import pytest
from pydantic import BaseModel, ValidationError

from aura.ai.capabilities import ModelMetadata, ProviderCapabilities
from aura.ai.contracts import (
    GenerationParameters,
    GenerationRequest,
    GenerationResponse,
    Message,
    MessageRole,
    StreamingChunk,
    StructuredGenerationRequest,
    StructuredGenerationResponse,
    TokenUsage,
)


class Answer(BaseModel):
    """Example schema used to validate structured generation contracts."""

    answer: str
    confidence: float


def test_message_accepts_supported_roles() -> None:
    message = Message(role=MessageRole.USER, content="Hello")

    assert message.role is MessageRole.USER
    assert message.content == "Hello"


@pytest.mark.parametrize("content", ["", "   "])
def test_message_rejects_empty_content(content: str) -> None:
    with pytest.raises(ValidationError):
        Message(role=MessageRole.USER, content=content)


def test_message_is_immutable_and_rejects_unknown_fields() -> None:
    message = Message(role=MessageRole.USER, content="Hello")

    with pytest.raises(ValidationError):
        message.content = "Changed"  # type: ignore[misc]

    with pytest.raises(ValidationError):
        Message(role=MessageRole.USER, content="Hello", vendor_option=True)  # type: ignore[call-arg]


def test_generation_request_uses_provider_neutral_parameters() -> None:
    request = GenerationRequest(
        model_id="qwen2.5:3b",
        messages=(Message(role=MessageRole.USER, content="Explain async"),),
        parameters=GenerationParameters(temperature=0.2, max_tokens=256),
    )

    assert request.model_id == "qwen2.5:3b"
    assert request.parameters.temperature == 0.2
    assert request.parameters.max_tokens == 256


@pytest.mark.parametrize(
    "parameters",
    [
        {"temperature": -0.1},
        {"temperature": 2.1},
        {"top_p": 0},
        {"top_p": 1.1},
        {"max_tokens": 0},
        {"max_tokens": -1},
    ],
)
def test_generation_parameters_reject_invalid_values(parameters: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        GenerationParameters(**parameters)


def test_generation_request_requires_at_least_one_message() -> None:
    with pytest.raises(ValidationError):
        GenerationRequest(model_id="model", messages=())


def test_generation_response_accepts_optional_usage() -> None:
    response = GenerationResponse(
        provider_id="ollama",
        model_id="qwen2.5:3b",
        content="Async code uses an event loop.",
        usage=TokenUsage(input_tokens=10, output_tokens=8, total_tokens=18),
    )

    assert response.usage is not None
    assert response.usage.total_tokens == 18


def test_streaming_chunk_validates_order_index() -> None:
    chunk = StreamingChunk(
        provider_id="ollama",
        model_id="qwen2.5:3b",
        index=0,
        delta="Hello",
    )

    assert chunk.index == 0
    assert chunk.is_final is False

    with pytest.raises(ValidationError):
        StreamingChunk(
            provider_id="ollama",
            model_id="qwen2.5:3b",
            index=-1,
            delta="Hello",
        )


def test_structured_request_requires_a_pydantic_model_class() -> None:
    request = StructuredGenerationRequest(
        model_id="model",
        messages=(Message(role=MessageRole.USER, content="Answer"),),
        response_model=Answer,
    )

    assert request.response_model is Answer

    with pytest.raises(ValidationError):
        StructuredGenerationRequest(
            model_id="model",
            messages=(Message(role=MessageRole.USER, content="Answer"),),
            response_model=dict,  # type: ignore[arg-type]
        )


def test_structured_response_carries_validated_model_instance() -> None:
    answer = Answer(answer="42", confidence=0.99)
    response = StructuredGenerationResponse(
        provider_id="test",
        model_id="test-model",
        output=answer,
    )

    assert response.output is answer


def test_provider_capabilities_default_to_conservative_support() -> None:
    capabilities = ProviderCapabilities()

    assert capabilities.text_generation is True
    assert capabilities.streaming is False
    assert capabilities.structured_output is False
    assert capabilities.model_listing is False
    assert capabilities.model_unloading is False


def test_model_metadata_validates_identity_and_limits() -> None:
    metadata = ModelMetadata(
        provider_id="ollama",
        model_id="qwen2.5:3b",
        context_window=32768,
        max_output_tokens=4096,
        capabilities=ProviderCapabilities(streaming=True),
    )

    assert metadata.context_window == 32768
    assert metadata.capabilities.streaming is True

    with pytest.raises(ValidationError):
        ModelMetadata(provider_id="ollama", model_id="model", context_window=0)


def test_streaming_chunk_preserves_token_whitespace_while_validating_ids() -> None:
    chunk = StreamingChunk(
        provider_id=" ollama ",
        model_id=" qwen2.5:3b ",
        index=1,
        delta=" world\n",
    )

    assert chunk.provider_id == "ollama"
    assert chunk.model_id == "qwen2.5:3b"
    assert chunk.delta == " world\n"

    with pytest.raises(ValidationError):
        StreamingChunk(
            provider_id="   ",
            model_id="qwen2.5:3b",
            index=0,
            delta=" ",
        )


def test_generation_response_preserves_indentation_and_newlines() -> None:
    response = GenerationResponse(
        provider_id="ollama",
        model_id="qwen2.5:3b",
        content="    return 42\n",
    )

    assert response.content == "    return 42\n"
