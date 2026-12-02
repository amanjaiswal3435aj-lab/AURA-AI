import asyncio

import pytest
import pytest_asyncio

from aura.core.event_bus import EventBus
from aura.core.exceptions import (
    StateManagerStateError,
    StateVersionConflictError,
)
from aura.core.state import StateChanged, StateManager, StateManagerStatus


@pytest_asyncio.fixture
async def state_context():
    event_bus = EventBus()
    await event_bus.start()

    manager = StateManager(event_bus)
    await manager.start()

    yield manager, event_bus

    await manager.stop()
    await event_bus.stop()


@pytest.mark.asyncio
async def test_manager_starts_in_running_state(state_context):
    manager, _ = state_context

    assert manager.status == StateManagerStatus.RUNNING


@pytest.mark.asyncio
async def test_set_and_get_state(state_context):
    manager, _ = state_context

    await manager.set("username", "AURA")

    assert await manager.get("username") == "AURA"


@pytest.mark.asyncio
async def test_update_increments_version_once(state_context):
    manager, _ = state_context

    await manager.update(
        {
            "username": "AURA",
            "theme": "dark",
            "language": "en",
        }
    )

    snapshot = await manager.snapshot()

    assert snapshot.version == 1
    assert snapshot.values["username"] == "AURA"
    assert snapshot.values["theme"] == "dark"
    assert snapshot.values["language"] == "en"


@pytest.mark.asyncio
async def test_no_op_update_does_not_increment_version(state_context):
    manager, _ = state_context

    await manager.set("theme", "dark")
    first_snapshot = await manager.snapshot()

    await manager.set("theme", "dark")
    second_snapshot = await manager.snapshot()

    assert first_snapshot.version == 1
    assert second_snapshot.version == 1


@pytest.mark.asyncio
async def test_state_values_are_defensively_copied(state_context):
    manager, _ = state_context

    original = {
        "preferences": {
            "theme": "dark",
            "features": ["voice", "tasks"],
        }
    }

    await manager.set("settings", original)

    # Mutating the original input must not change stored state.
    original["preferences"]["features"].append("external")

    # Mutating a retrieved value must not change stored state.
    retrieved = await manager.get("settings")
    retrieved["preferences"]["features"].append("retrieved")

    stored = await manager.get("settings")

    assert stored["preferences"]["features"] == ["voice", "tasks"]


@pytest.mark.asyncio
async def test_snapshot_is_read_only_and_detached(state_context):
    manager, _ = state_context

    await manager.set("username", "AURA")

    snapshot = await manager.snapshot()

    with pytest.raises(TypeError):
        snapshot.values["username"] = "Modified"

    await manager.set("username", "Updated")

    # An earlier snapshot must remain detached from later state changes.
    assert snapshot.values["username"] == "AURA"
    assert (await manager.get("username")) == "Updated"


@pytest.mark.asyncio
async def test_expected_version_prevents_stale_update(state_context):
    manager, _ = state_context

    await manager.set("theme", "dark", expected_version=0)

    with pytest.raises(StateVersionConflictError):
        await manager.set(
            "theme",
            "light",
            expected_version=0,
        )

    assert await manager.get("theme") == "dark"
    assert (await manager.snapshot()).version == 1


@pytest.mark.asyncio
async def test_concurrent_updates_with_same_version_allow_only_one(state_context):
    manager, _ = state_context

    results = await asyncio.gather(
        manager.set("first", 1, expected_version=0),
        manager.set("second", 2, expected_version=0),
        return_exceptions=True,
    )

    successful = [result for result in results if not isinstance(result, Exception)]

    conflicts = [result for result in results if isinstance(result, StateVersionConflictError)]

    assert len(successful) == 1
    assert len(conflicts) == 1
    assert (await manager.snapshot()).version == 1


@pytest.mark.asyncio
async def test_delete_removes_existing_key_and_updates_version(state_context):
    manager, _ = state_context

    await manager.set("temporary", "value")

    deleted = await manager.delete("temporary")
    deleted_again = await manager.delete("temporary")

    assert deleted is True
    assert deleted_again is False
    assert (await manager.snapshot()).version == 2


@pytest.mark.asyncio
async def test_state_changes_are_published_to_event_bus(state_context):
    manager, event_bus = state_context
    received_events = []

    async def handle_state_changed(event: StateChanged):
        received_events.append(event)

    event_bus.subscribe(StateChanged, handle_state_changed)

    await manager.update(
        {
            "theme": "dark",
            "language": "en",
        }
    )

    assert len(received_events) == 1

    event = received_events[0]

    assert event.version == 1
    assert set(event.changed_keys) == {"theme", "language"}
    assert event.snapshot.version == 1
    assert event.snapshot.values["theme"] == "dark"


@pytest.mark.asyncio
async def test_shutdown_waits_for_active_state_notifications(state_context):
    manager, event_bus = state_context

    notification_started = asyncio.Event()
    release_notification = asyncio.Event()

    async def blocking_handler(event: StateChanged):
        notification_started.set()
        await release_notification.wait()

    event_bus.subscribe(StateChanged, blocking_handler)

    update_task = asyncio.create_task(manager.set("theme", "dark"))

    await asyncio.wait_for(notification_started.wait(), timeout=2)

    shutdown_task = asyncio.create_task(manager.stop())

    # Give shutdown an opportunity to enter its waiting state.
    await asyncio.sleep(0)

    assert manager.status == StateManagerStatus.STOPPING
    assert not shutdown_task.done()

    release_notification.set()

    await asyncio.wait_for(update_task, timeout=2)
    await asyncio.wait_for(shutdown_task, timeout=2)

    assert manager.status == StateManagerStatus.STOPPED


@pytest.mark.asyncio
async def test_notification_handler_cannot_stop_its_manager(state_context):
    manager, event_bus = state_context

    async def blocking_shutdown():
        with pytest.raises(StateManagerStateError):
            await manager.stop()

    async def handle_state_changed(event: StateChanged):
        with pytest.raises(StateManagerStateError):
            await manager.stop()

        await asyncio.create_task(blocking_shutdown())

    event_bus.subscribe(StateChanged, handle_state_changed)

    await manager.set("theme", "dark")

    assert manager.status is StateManagerStatus.RUNNING
    assert manager.active_notifications == 0
