"""Tests for AURA AI internal messaging contracts."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID

import pytest

from aura.core.messaging import MessageEnvelope


def test_message_envelope_stores_payload_and_sender() -> None:
    message = MessageEnvelope[str](
        payload="database_backup",
        sender="backup_service",
    )

    assert message.payload == "database_backup"
    assert message.sender == "backup_service"


def test_message_envelope_generates_unique_ids() -> None:
    first = MessageEnvelope[str](payload="first")
    second = MessageEnvelope[str](payload="second")

    assert isinstance(first.message_id, UUID)
    assert isinstance(second.message_id, UUID)
    assert first.message_id != second.message_id


def test_message_envelope_generates_timezone_aware_timestamp() -> None:
    message = MessageEnvelope[str](payload="test")

    assert message.sent_at.tzinfo is UTC
    assert message.sent_at.utcoffset() == timedelta(0)


def test_message_envelope_preserves_correlation_metadata() -> None:
    correlation_id = UUID("12345678-1234-5678-1234-567812345678")
    causation_id = UUID("87654321-4321-8765-4321-876543218765")

    message = MessageEnvelope[dict[str, str]](
        payload={"operation": "backup"},
        correlation_id=correlation_id,
        causation_id=causation_id,
        sender="backup_service",
    )

    assert message.correlation_id == correlation_id
    assert message.causation_id == causation_id


def test_message_envelope_rejects_none_payload() -> None:
    with pytest.raises(ValueError, match="payload cannot be None"):
        MessageEnvelope[str](payload=None)  # type: ignore[arg-type]


def test_message_envelope_rejects_naive_timestamp() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        MessageEnvelope[str](
            payload="test",
            sent_at=datetime(2026, 12, 2),
        )


def test_message_envelope_accepts_non_utc_aware_timestamp() -> None:
    india_timezone = timezone(timedelta(hours=5, minutes=30))
    timestamp = datetime(
        2026,
        12,
        2,
        10,
        30,
        tzinfo=india_timezone,
    )

    message = MessageEnvelope[str](
        payload="test",
        sent_at=timestamp,
    )

    assert message.sent_at == timestamp
    assert message.sent_at.utcoffset() == timedelta(hours=5, minutes=30)


@pytest.mark.parametrize("sender", ["", " ", "\t"])
def test_message_envelope_rejects_blank_sender(sender: str) -> None:
    with pytest.raises(ValueError, match="sender cannot be empty"):
        MessageEnvelope[str](
            payload="test",
            sender=sender,
        )


def test_message_envelope_allows_missing_sender() -> None:
    message = MessageEnvelope[str](payload="test")

    assert message.sender is None


def test_message_envelope_is_immutable() -> None:
    message = MessageEnvelope[str](payload="original")

    with pytest.raises(FrozenInstanceError):
        message.payload = "modified"  # type: ignore[misc]
