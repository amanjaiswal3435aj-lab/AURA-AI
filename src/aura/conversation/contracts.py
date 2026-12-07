"""Immutable domain contracts for conversations, messages, and search results."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from aura.ai.contracts import MessageRole


class ConversationStatus(StrEnum):
    """Supported conversation persistence states."""

    ACTIVE = "active"
    ARCHIVED = "archived"


StrippedOptionalTitle = (
    Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=200),
    ]
    | None
)


def _require_aware_datetime(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"'{field_name}' must be a timezone-aware datetime.")
    return value


class ConversationRecord(BaseModel):
    """Immutable persisted metadata snapshot for one conversation."""

    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)

    conversation_id: UUID
    session_id: UUID | None = None
    title: StrippedOptionalTitle = None
    status: ConversationStatus = ConversationStatus.ACTIVE
    summary: str | None = None
    summary_through_sequence: int = Field(default=0, ge=0)
    message_count: int = Field(default=0, ge=0)
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def validate_aware_timestamps(cls, value: datetime, info) -> datetime:
        return _require_aware_datetime(value, info.field_name or "timestamp")


class ConversationMessage(BaseModel):
    """Immutable persisted conversation message preserving exact content whitespace."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=False,
        validate_default=True,
    )

    message_id: UUID
    conversation_id: UUID
    sequence: int = Field(ge=1)
    role: MessageRole
    content: str = Field(min_length=1)
    provider_id: str | None = Field(default=None, max_length=100)
    model_id: str | None = Field(default=None, max_length=200)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def validate_created_at(cls, value: datetime) -> datetime:
        return _require_aware_datetime(value, "created_at")


class ConversationSearchHit(BaseModel):
    """One persisted message match returned by conversation search."""

    model_config = ConfigDict(
        frozen=True,
        extra="forbid",
        str_strip_whitespace=False,
        validate_default=True,
    )

    conversation_id: UUID
    conversation_title: str | None = None
    message_id: UUID
    sequence: int = Field(ge=1)
    role: MessageRole
    snippet: str
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def validate_created_at(cls, value: datetime) -> datetime:
        return _require_aware_datetime(value, "created_at")
