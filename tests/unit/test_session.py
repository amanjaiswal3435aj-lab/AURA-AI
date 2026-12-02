"""Tests for session data models and event contracts."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from aura.core.events import Event
from aura.core.exceptions import InvalidSessionMetadataError
from aura.core.session import (
    Session,
    SessionClosed,
    SessionCreated,
    SessionMetadataUpdated,
    SessionStatus,
)


def create_session(
    *,
    metadata: dict[str, object] | None = None,
    status: SessionStatus = SessionStatus.ACTIVE,
    closed_at: datetime | None = None,
    version: int = 0,
) -> Session:
    """Create a valid session for contract tests."""
    now = datetime.now(UTC)

    return Session(
        session_id=uuid4(),
        status=status,
        created_at=now,
        last_activity_at=now,
        closed_at=closed_at,
        version=version,
        metadata=metadata or {},
    )


def test_session_has_expected_initial_values() -> None:
    session = create_session()

    assert isinstance(session.session_id, type(uuid4()))
    assert session.status is SessionStatus.ACTIVE
    assert session.version == 0
    assert session.closed_at is None
    assert session.metadata == {}


def test_session_metadata_is_defensively_copied() -> None:
    original = {
        "preferences": {
            "theme": "dark",
            "features": ["voice", "tasks"],
        }
    }

    session = create_session(metadata=original)

    original["preferences"]["features"].append("external")

    assert session.metadata["preferences"]["features"] == [
        "voice",
        "tasks",
    ]


def test_session_metadata_top_level_mapping_is_read_only() -> None:
    session = create_session(metadata={"theme": "dark"})

    with pytest.raises(TypeError):
        session.metadata["theme"] = "light"


def test_session_fields_are_immutable() -> None:
    session = create_session()

    with pytest.raises(FrozenInstanceError):
        session.status = SessionStatus.CLOSED


@pytest.mark.parametrize(
    "metadata",
    [
        None,
        [],
        "invalid",
    ],
)
def test_session_rejects_invalid_metadata(metadata: object) -> None:
    now = datetime.now(UTC)

    with pytest.raises(InvalidSessionMetadataError):
        Session(
            session_id=uuid4(),
            status=SessionStatus.ACTIVE,
            created_at=now,
            last_activity_at=now,
            metadata=metadata,  # type: ignore[arg-type]
        )


@pytest.mark.parametrize(
    "key",
    [
        "",
        " ",
        "\t",
        123,
    ],
)
def test_session_rejects_invalid_metadata_keys(key: object) -> None:
    with pytest.raises(InvalidSessionMetadataError):
        create_session(
            metadata={key: "value"}  # type: ignore[dict-item]
        )


def test_session_rejects_naive_timestamps() -> None:
    naive_timestamp = datetime.now()

    with pytest.raises(ValueError, match="timezone-aware"):
        Session(
            session_id=uuid4(),
            status=SessionStatus.ACTIVE,
            created_at=naive_timestamp,
            last_activity_at=datetime.now(UTC),
        )


def test_active_session_cannot_have_closed_timestamp() -> None:
    now = datetime.now(UTC)

    with pytest.raises(ValueError, match="active session"):
        Session(
            session_id=uuid4(),
            status=SessionStatus.ACTIVE,
            created_at=now,
            last_activity_at=now,
            closed_at=now,
        )


def test_closed_session_requires_closed_timestamp() -> None:
    now = datetime.now(UTC)

    with pytest.raises(ValueError, match="must have a closed_at"):
        Session(
            session_id=uuid4(),
            status=SessionStatus.CLOSED,
            created_at=now,
            last_activity_at=now,
        )


def test_session_rejects_negative_version() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        create_session(version=-1)


def test_session_created_event_inherits_event_contract() -> None:
    session = create_session()

    event = SessionCreated(session=session)

    assert isinstance(event, Event)
    assert event.session is session
    assert event.event_id is not None
    assert event.occurred_at.tzinfo is not None


def test_session_metadata_updated_event_contains_changed_keys() -> None:
    session = create_session(metadata={"theme": "dark"})

    event = SessionMetadataUpdated(
        session=session,
        changed_keys=("theme",),
    )

    assert isinstance(event, Event)
    assert event.changed_keys == ("theme",)


def test_session_closed_event_contains_closed_snapshot() -> None:
    now = datetime.now(UTC)

    session = create_session(
        status=SessionStatus.CLOSED,
        closed_at=now,
        version=1,
    )

    event = SessionClosed(session=session)

    assert isinstance(event, Event)
    assert event.session.status is SessionStatus.CLOSED
    assert event.session.closed_at == now
