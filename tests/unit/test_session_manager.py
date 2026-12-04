"""Tests for the asynchronous AURA AI Session Manager."""

import asyncio
from uuid import uuid4

import pytest
import pytest_asyncio

from aura.core.event_bus import EventBus
from aura.core.exceptions import (
    SessionManagerStateError,
    SessionNotFoundError,
    SessionShutdownError,
    SessionVersionConflictError,
)
from aura.core.session import (
    Session,
    SessionClosed,
    SessionCreated,
    SessionMetadataUpdated,
    SessionStatus,
)
from aura.core.session_manager import SessionManager, SessionManagerStatus


@pytest_asyncio.fixture
async def session_context():
    """Provide a running EventBus and SessionManager."""
    event_bus = EventBus()
    await event_bus.start()

    manager = SessionManager(event_bus)
    await manager.start()

    yield manager, event_bus

    await manager.stop()
    await event_bus.stop()


def test_session_manager_initial_state() -> None:
    manager = SessionManager(EventBus())

    assert manager.name == "session_manager"
    assert manager.status is SessionManagerStatus.CREATED
    assert manager.active_session_count == 0
    assert manager.closed_session_count == 0
    assert manager.active_notifications == 0


@pytest.mark.asyncio
async def test_start_requires_running_event_bus() -> None:
    event_bus = EventBus()
    manager = SessionManager(event_bus)

    with pytest.raises(SessionManagerStateError):
        await manager.start()

    assert manager.status is SessionManagerStatus.CREATED

    await event_bus.start()
    await manager.start()

    assert manager.status is SessionManagerStatus.RUNNING

    await manager.stop()
    await event_bus.stop()


@pytest.mark.asyncio
async def test_start_rejects_duplicate_startup(session_context) -> None:
    manager, _ = session_context

    with pytest.raises(SessionManagerStateError):
        await manager.start()


@pytest.mark.asyncio
async def test_create_session_generates_unique_identifier(session_context) -> None:
    manager, _ = session_context

    first = await manager.create_session()
    second = await manager.create_session()

    assert first.session_id != second.session_id
    assert first.status is SessionStatus.ACTIVE
    assert second.status is SessionStatus.ACTIVE

    assert manager.active_session_count == 2


@pytest.mark.asyncio
async def test_create_session_publishes_event(session_context) -> None:
    manager, event_bus = session_context
    received: list[SessionCreated] = []

    async def handler(event: SessionCreated) -> None:
        received.append(event)

    event_bus.subscribe(SessionCreated, handler)

    session = await manager.create_session({"purpose": "coding"})

    assert len(received) == 1
    assert received[0].session.session_id == session.session_id
    assert received[0].session.metadata["purpose"] == "coding"


@pytest.mark.asyncio
async def test_get_session_returns_active_session(session_context) -> None:
    manager, _ = session_context

    created = await manager.create_session({"purpose": "coding"})
    retrieved = await manager.get_session(created.session_id)

    assert retrieved == created
    assert retrieved is not created


@pytest.mark.asyncio
async def test_get_session_rejects_unknown_identifier(session_context) -> None:
    manager, _ = session_context

    with pytest.raises(SessionNotFoundError):
        await manager.get_session(uuid4())


@pytest.mark.asyncio
async def test_list_active_sessions_returns_creation_order(session_context) -> None:
    manager, _ = session_context

    first = await manager.create_session()
    second = await manager.create_session()
    third = await manager.create_session()

    sessions = await manager.list_active_sessions()

    assert tuple(session.session_id for session in sessions) == (
        first.session_id,
        second.session_id,
        third.session_id,
    )


@pytest.mark.asyncio
async def test_session_metadata_isolated_from_external_mutation(session_context) -> None:
    manager, _ = session_context

    original = {
        "preferences": {
            "theme": "dark",
            "features": ["voice", "tasks"],
        }
    }

    session = await manager.create_session(original)

    original["preferences"]["features"].append("external")

    # Modify a returned snapshot.
    session.metadata["preferences"]["features"].append("snapshot")

    stored = await manager.get_session(session.session_id)

    assert stored.metadata["preferences"]["features"] == [
        "voice",
        "tasks",
    ]


@pytest.mark.asyncio
async def test_update_metadata_merges_values_and_increments_version(
    session_context,
) -> None:
    manager, _ = session_context

    created = await manager.create_session(
        {
            "theme": "dark",
            "language": "en",
        }
    )

    updated = await manager.update_metadata(
        created.session_id,
        {"language": "hi", "voice": True},
    )

    assert updated.version == 1
    assert updated.metadata["theme"] == "dark"
    assert updated.metadata["language"] == "hi"
    assert updated.metadata["voice"] is True
    assert updated.last_activity_at >= created.last_activity_at


@pytest.mark.asyncio
async def test_update_metadata_publishes_event(session_context) -> None:
    manager, event_bus = session_context
    received: list[SessionMetadataUpdated] = []

    async def handler(event: SessionMetadataUpdated) -> None:
        received.append(event)

    event_bus.subscribe(SessionMetadataUpdated, handler)

    session = await manager.create_session({"theme": "dark"})

    updated = await manager.update_metadata(
        session.session_id,
        {"theme": "light"},
    )

    assert len(received) == 1
    assert received[0].session.version == 1
    assert received[0].changed_keys == ("theme",)
    assert updated.metadata["theme"] == "light"


@pytest.mark.asyncio
async def test_no_op_metadata_update_does_not_increment_version(
    session_context,
) -> None:
    manager, event_bus = session_context
    received: list[SessionMetadataUpdated] = []

    async def handler(event: SessionMetadataUpdated) -> None:
        received.append(event)

    event_bus.subscribe(SessionMetadataUpdated, handler)

    session = await manager.create_session({"theme": "dark"})

    updated = await manager.update_metadata(
        session.session_id,
        {"theme": "dark"},
    )

    assert updated.version == 0
    assert received == []


@pytest.mark.asyncio
async def test_stale_session_version_is_rejected(session_context) -> None:
    manager, _ = session_context

    session = await manager.create_session()

    await manager.update_metadata(
        session.session_id,
        {"theme": "dark"},
        expected_version=0,
    )

    with pytest.raises(SessionVersionConflictError):
        await manager.update_metadata(
            session.session_id,
            {"theme": "light"},
            expected_version=0,
        )

    current = await manager.get_session(session.session_id)

    assert current.version == 1
    assert current.metadata["theme"] == "dark"


@pytest.mark.asyncio
async def test_concurrent_updates_with_same_version_allow_only_one(
    session_context,
) -> None:
    manager, _ = session_context

    session = await manager.create_session()

    results = await asyncio.gather(
        manager.update_metadata(
            session.session_id,
            {"first": True},
            expected_version=0,
        ),
        manager.update_metadata(
            session.session_id,
            {"second": True},
            expected_version=0,
        ),
        return_exceptions=True,
    )

    successful = [result for result in results if isinstance(result, Session)]

    conflicts = [result for result in results if isinstance(result, SessionVersionConflictError)]

    assert len(successful) == 1
    assert len(conflicts) == 1

    current = await manager.get_session(session.session_id)

    assert current.version == 1


@pytest.mark.asyncio
async def test_close_session_removes_session_and_publishes_event(
    session_context,
) -> None:
    manager, event_bus = session_context
    received: list[SessionClosed] = []

    async def handler(event: SessionClosed) -> None:
        received.append(event)

    event_bus.subscribe(SessionClosed, handler)

    session = await manager.create_session()

    result = await manager.close_session(session.session_id)

    assert result is True
    assert manager.active_session_count == 0
    assert manager.closed_session_count == 1

    assert len(received) == 1
    assert received[0].session.status is SessionStatus.CLOSED
    assert received[0].session.version == session.version + 1
    assert received[0].session.closed_at is not None


@pytest.mark.asyncio
async def test_repeated_session_closure_returns_false(session_context) -> None:
    manager, event_bus = session_context
    received: list[SessionClosed] = []

    async def handler(event: SessionClosed) -> None:
        received.append(event)

    event_bus.subscribe(SessionClosed, handler)

    session = await manager.create_session()

    assert await manager.close_session(session.session_id) is True
    assert await manager.close_session(session.session_id) is False

    assert len(received) == 1


@pytest.mark.asyncio
async def test_close_unknown_session_raises_error(session_context) -> None:
    manager, _ = session_context

    with pytest.raises(SessionNotFoundError):
        await manager.close_session(uuid4())


@pytest.mark.asyncio
async def test_closed_session_cannot_be_retrieved_or_updated(
    session_context,
) -> None:
    manager, _ = session_context

    session = await manager.create_session()
    await manager.close_session(session.session_id)

    with pytest.raises(SessionNotFoundError):
        await manager.get_session(session.session_id)

    with pytest.raises(SessionNotFoundError):
        await manager.update_metadata(
            session.session_id,
            {"theme": "dark"},
        )


@pytest.mark.asyncio
async def test_shutdown_closes_all_active_sessions_and_publishes_events(
    session_context,
) -> None:
    manager, event_bus = session_context
    received: list[SessionClosed] = []

    async def handler(event: SessionClosed) -> None:
        received.append(event)

    event_bus.subscribe(SessionClosed, handler)

    first = await manager.create_session()
    second = await manager.create_session()

    await manager.stop()

    assert manager.status is SessionManagerStatus.STOPPED
    assert manager.active_session_count == 0
    assert manager.closed_session_count == 2

    assert len(received) == 2

    closed_ids = {event.session.session_id for event in received}

    assert closed_ids == {first.session_id, second.session_id}

    assert all(event.session.status is SessionStatus.CLOSED for event in received)


@pytest.mark.asyncio
async def test_shutdown_is_idempotent(session_context) -> None:
    manager, _ = session_context

    await manager.create_session()

    await manager.stop()
    await manager.stop()

    assert manager.status is SessionManagerStatus.STOPPED
    assert manager.active_session_count == 0


@pytest.mark.asyncio
async def test_shutdown_waits_for_active_notifications(session_context) -> None:
    manager, event_bus = session_context

    notification_started = asyncio.Event()
    release_notification = asyncio.Event()

    async def blocking_handler(event: SessionCreated) -> None:
        notification_started.set()
        await release_notification.wait()

    event_bus.subscribe(SessionCreated, blocking_handler)

    create_task = asyncio.create_task(manager.create_session())

    await asyncio.wait_for(notification_started.wait(), timeout=2)

    shutdown_task = asyncio.create_task(manager.stop())

    await asyncio.sleep(0)

    assert manager.status is SessionManagerStatus.STOPPING
    assert not shutdown_task.done()

    release_notification.set()

    await asyncio.wait_for(create_task, timeout=2)
    await asyncio.wait_for(shutdown_task, timeout=2)

    assert manager.status is SessionManagerStatus.STOPPED
    assert manager.active_session_count == 0


@pytest.mark.asyncio
async def test_notification_handler_cannot_stop_its_manager(
    session_context,
) -> None:
    manager, event_bus = session_context

    async def child_shutdown() -> None:
        with pytest.raises(SessionManagerStateError):
            await manager.stop()

    async def handler(event: SessionCreated) -> None:
        with pytest.raises(SessionManagerStateError):
            await manager.stop()

        await asyncio.create_task(child_shutdown())

    event_bus.subscribe(SessionCreated, handler)

    await manager.create_session()

    assert manager.status is SessionManagerStatus.RUNNING
    assert manager.active_notifications == 0


@pytest.mark.asyncio
async def test_shutdown_collects_session_notification_failures(
    session_context,
) -> None:
    manager, event_bus = session_context

    async def failing_handler(event: SessionClosed) -> None:
        raise RuntimeError("Simulated session notification failure")

    event_bus.subscribe(SessionClosed, failing_handler)

    await manager.create_session()
    await manager.create_session()

    with pytest.raises(SessionShutdownError) as error:
        await manager.stop()

    assert len(error.value.failures) == 2
    assert manager.status is SessionManagerStatus.STOPPED
    assert manager.active_session_count == 0


@pytest.mark.asyncio
async def test_session_mutations_are_rejected_after_shutdown(
    session_context,
) -> None:
    manager, _ = session_context

    await manager.create_session()
    await manager.stop()

    with pytest.raises(SessionManagerStateError):
        await manager.create_session()

    with pytest.raises(SessionManagerStateError):
        await manager.list_active_sessions()


@pytest.mark.asyncio
async def test_cancelled_creation_notification_releases_tracking(
    session_context,
) -> None:
    manager, event_bus = session_context

    notification_started = asyncio.Event()

    async def blocking_handler(event: SessionCreated) -> None:
        notification_started.set()
        await asyncio.Event().wait()

    event_bus.subscribe(SessionCreated, blocking_handler)

    creation_task = asyncio.create_task(manager.create_session())

    await asyncio.wait_for(notification_started.wait(), timeout=2)

    creation_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await creation_task

    assert manager.active_notifications == 0
    assert manager.active_session_count == 1

    # The session was committed before notification dispatch.
    sessions = await manager.list_active_sessions()

    assert len(sessions) == 1


@pytest.mark.asyncio
async def test_cancelled_shutdown_can_be_retried_after_notifications_drain(
    session_context,
) -> None:
    manager, event_bus = session_context

    notification_started = asyncio.Event()
    release_notification = asyncio.Event()

    async def blocking_handler(event: SessionCreated) -> None:
        notification_started.set()
        await release_notification.wait()

    event_bus.subscribe(SessionCreated, blocking_handler)

    creation_task = asyncio.create_task(manager.create_session())

    await asyncio.wait_for(notification_started.wait(), timeout=2)

    shutdown_task = asyncio.create_task(manager.stop())

    await asyncio.sleep(0)

    assert manager.status is SessionManagerStatus.STOPPING

    shutdown_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await shutdown_task

    assert manager.status is SessionManagerStatus.STOPPING
    assert manager.active_session_count == 1
    assert manager.active_notifications == 1

    release_notification.set()

    await asyncio.wait_for(creation_task, timeout=2)

    # Retry shutdown after the existing notification has finished.
    await asyncio.wait_for(manager.stop(), timeout=2)

    assert manager.status is SessionManagerStatus.STOPPED
    assert manager.active_session_count == 0


@pytest.mark.asyncio
async def test_shutdown_attempts_remaining_notifications_after_cancellation(
    session_context,
) -> None:
    manager, event_bus = session_context

    first = await manager.create_session()
    second = await manager.create_session()

    notification_started = asyncio.Event()
    received_ids = []

    async def blocking_handler(event: SessionClosed) -> None:
        received_ids.append(event.session.session_id)

        if len(received_ids) == 1:
            notification_started.set()
            await asyncio.Event().wait()

    event_bus.subscribe(SessionClosed, blocking_handler)

    shutdown_task = asyncio.create_task(manager.stop())

    await asyncio.wait_for(notification_started.wait(), timeout=2)

    shutdown_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(shutdown_task, timeout=2)

    assert set(received_ids) == {
        first.session_id,
        second.session_id,
    }

    assert manager.status is SessionManagerStatus.STOPPED
    assert manager.active_session_count == 0
    assert manager.active_notifications == 0


@pytest.mark.asyncio
async def test_session_mutations_are_rejected_during_shutdown(
    session_context,
) -> None:
    manager, event_bus = session_context

    existing_session = await manager.create_session({"theme": "dark"})

    notification_started = asyncio.Event()
    release_notification = asyncio.Event()

    async def blocking_handler(event: SessionCreated) -> None:
        notification_started.set()
        await release_notification.wait()

    event_bus.subscribe(SessionCreated, blocking_handler)

    creation_task = asyncio.create_task(manager.create_session())

    await asyncio.wait_for(notification_started.wait(), timeout=2)

    shutdown_task = asyncio.create_task(manager.stop())

    await asyncio.sleep(0)

    assert manager.status is SessionManagerStatus.STOPPING

    # Existing session reads remain available while notifications drain.
    retrieved = await manager.get_session(existing_session.session_id)

    assert retrieved.session_id == existing_session.session_id

    sessions = await manager.list_active_sessions()
    assert len(sessions) == 2

    # New mutations must be rejected.
    with pytest.raises(SessionManagerStateError):
        await manager.create_session()

    with pytest.raises(SessionManagerStateError):
        await manager.update_metadata(
            existing_session.session_id,
            {"theme": "light"},
        )

    with pytest.raises(SessionManagerStateError):
        await manager.close_session(existing_session.session_id)

    release_notification.set()

    await asyncio.wait_for(creation_task, timeout=2)
    await asyncio.wait_for(shutdown_task, timeout=2)

    assert manager.status is SessionManagerStatus.STOPPED
    assert manager.active_session_count == 0
