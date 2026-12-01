"""Typed event contracts for AURA AI."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol, TypeVar
from uuid import UUID, uuid4


@dataclass(frozen=True, slots=True, kw_only=True)
class Event:
    """Base contract for application events.

    Events are immutable and carry metadata for tracing and correlation.
    """

    event_id: UUID = field(default_factory=uuid4)
    occurred_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    correlation_id: UUID | None = None
    causation_id: UUID | None = None

    def __post_init__(self) -> None:
        """Ensure event timestamps are timezone-aware."""
        if self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("Event timestamps must be timezone-aware.")


EventT = TypeVar("EventT", bound=Event)


class EventHandler(Protocol[EventT]):
    """Contract implemented by asynchronous event handlers."""

    async def __call__(self, event: EventT) -> None:
        """Handle an application event."""
        ...
