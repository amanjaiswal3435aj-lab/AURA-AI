"""Session data models and event contracts for AURA AI."""

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType
from uuid import UUID

from aura.core.events import Event
from aura.core.exceptions import InvalidSessionMetadataError


class SessionStatus(StrEnum):
    """Supported individual session lifecycle states."""

    ACTIVE = "active"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class Session:
    """Immutable snapshot of an application interaction session.

    Session metadata is detached from external input and exposed through
    a read-only top-level mapping.

    Nested mutable metadata values are detached copies, not deeply
    immutable objects.
    """

    session_id: UUID
    status: SessionStatus
    created_at: datetime
    last_activity_at: datetime
    closed_at: datetime | None = None
    version: int = 0
    metadata: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Validate session fields and defensively copy metadata."""
        if not isinstance(self.session_id, UUID):
            raise TypeError("Session identifiers must be UUID instances.")

        if not isinstance(self.status, SessionStatus):
            raise TypeError("Session status must be a SessionStatus value.")

        self._validate_timestamp(self.created_at, "created_at")
        self._validate_timestamp(self.last_activity_at, "last_activity_at")

        if self.closed_at is not None:
            self._validate_timestamp(self.closed_at, "closed_at")

        if type(self.version) is not int or self.version < 0:
            raise ValueError("Session version must be a non-negative integer.")

        if self.status is SessionStatus.ACTIVE and self.closed_at is not None:
            raise ValueError("An active session cannot have a closed_at timestamp.")

        if self.status is SessionStatus.CLOSED and self.closed_at is None:
            raise ValueError("A closed session must have a closed_at timestamp.")

        object.__setattr__(
            self,
            "metadata",
            self._copy_metadata(self.metadata),
        )

    @staticmethod
    def _validate_timestamp(
        value: datetime,
        field_name: str,
    ) -> None:
        """Require timezone-aware session timestamps."""
        if not isinstance(value, datetime):
            raise TypeError(f"Session '{field_name}' must be a datetime.")

        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError(f"Session '{field_name}' must be timezone-aware.")

    @staticmethod
    def _copy_metadata(
        metadata: Mapping[str, object],
    ) -> Mapping[str, object]:
        """Validate, copy, and protect session metadata."""
        if not isinstance(metadata, Mapping):
            raise InvalidSessionMetadataError("Session metadata must be supplied as a mapping.")

        for key in metadata:
            if not isinstance(key, str) or not key.strip():
                raise InvalidSessionMetadataError(
                    "Session metadata keys must be non-empty strings."
                )

        try:
            copied_metadata = deepcopy(dict(metadata))

        except Exception as error:
            raise InvalidSessionMetadataError(
                "Session metadata values must support deep copying."
            ) from error

        return MappingProxyType(copied_metadata)


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionCreated(Event):
    """Published after a session is successfully created."""

    session: Session


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionMetadataUpdated(Event):
    """Published after session metadata changes."""

    session: Session
    changed_keys: tuple[str, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class SessionClosed(Event):
    """Published after a session is successfully closed."""

    session: Session
