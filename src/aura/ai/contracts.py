"""Provider-neutral AI request, response, and streaming contracts."""

from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from aura.ai.capabilities import ModelMetadata


class MessageRole(StrEnum):
    """Roles supported by the provider-neutral conversation contract."""

    SYSTEM = "system"
    USER = "user"
    ASSISTANT = "assistant"


class _ImmutableContract(BaseModel):
    """Shared strict configuration for public AI contracts."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=True,
        validate_default=True,
    )


class _PreserveWhitespaceContract(BaseModel):
    """Strict immutable contract for payloads whose text must keep exact whitespace."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=False,
        validate_default=True,
    )


NonEmptyText = Annotated[str, Field(min_length=1)]
StrippedNonEmptyText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
]
OptionalStrippedText = Annotated[str, StringConstraints(strip_whitespace=True)] | None


class Message(_ImmutableContract):
    """One system, user, or assistant message."""

    role: MessageRole
    content: NonEmptyText


class GenerationParameters(_ImmutableContract):
    """Provider-neutral generation controls; omitted values use provider defaults."""

    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, gt=0.0, le=1.0)
    max_tokens: int | None = Field(default=None, gt=0)
    stop_sequences: tuple[NonEmptyText, ...] = ()
    seed: int | None = None
    think: bool | None = None


class GenerationRequest(_ImmutableContract):
    """Input for ordinary text generation."""

    model_id: NonEmptyText
    messages: tuple[Message, ...] = Field(min_length=1)
    parameters: GenerationParameters = Field(default_factory=GenerationParameters)


class TokenUsage(_ImmutableContract):
    """Token accounting when a provider makes it available."""

    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)


class GenerationResponse(_PreserveWhitespaceContract):
    """Provider-neutral result from a completed generation request."""

    provider_id: StrippedNonEmptyText
    model_id: StrippedNonEmptyText
    content: str
    finish_reason: OptionalStrippedText = None
    usage: TokenUsage | None = None


class StructuredGenerationRequest(_ImmutableContract):
    """Generation request whose result must validate against a Pydantic model."""

    model_id: NonEmptyText
    messages: tuple[Message, ...] = Field(min_length=1)
    response_model: type[BaseModel]
    parameters: GenerationParameters = Field(default_factory=GenerationParameters)


class StructuredGenerationResponse(_ImmutableContract):
    """Validated structured result and provider metadata."""

    provider_id: NonEmptyText
    model_id: NonEmptyText
    output: BaseModel
    finish_reason: str | None = None
    usage: TokenUsage | None = None


class StreamingChunk(_PreserveWhitespaceContract):
    """One ordered piece of a streamed generation response."""

    provider_id: StrippedNonEmptyText
    model_id: StrippedNonEmptyText
    index: int = Field(ge=0)
    delta: str
    is_final: bool = False
    finish_reason: OptionalStrippedText = None
    usage: TokenUsage | None = None


__all__ = [
    "GenerationParameters",
    "GenerationRequest",
    "GenerationResponse",
    "Message",
    "MessageRole",
    "ModelMetadata",
    "StreamingChunk",
    "StructuredGenerationRequest",
    "StructuredGenerationResponse",
    "TokenUsage",
]
