"""Internal messaging contracts for AURA AI."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol, TypeVar
from uuid import UUID, uuid4

MessageT = TypeVar("MessageT")


@dataclass(frozen=True, slots=True)
class MessageEnvelope[T]:
    """Immutable envelope containing an internal application message."""

    payload: T
    message_id: UUID = field(default_factory=uuid4)
    sent_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    correlation_id: UUID | None = None
    causation_id: UUID | None = None
    sender: str | None = None

    def __post_init__(self) -> None:
        """Validate message metadata."""
        if self.payload is None:
            raise ValueError("Message payload cannot be None.")

        if self.sent_at.tzinfo is None or self.sent_at.utcoffset() is None:
            raise ValueError("Message timestamps must be timezone-aware.")

        if self.sender is not None and not self.sender.strip():
            raise ValueError("Message sender cannot be empty.")


class MessageHandler[T](Protocol):
    """Contract implemented by asynchronous internal message handlers."""

    async def handle(self, message: MessageEnvelope[T]) -> None:
        """Process an internal application message."""
        ...


class MessageSender(Protocol):
    """Contract for components capable of sending internal messages."""

    async def send(self, message: MessageEnvelope[object]) -> None:
        """Send an internal application message."""
        ...
