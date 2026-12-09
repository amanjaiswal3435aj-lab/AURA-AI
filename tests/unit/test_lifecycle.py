"""Tests for asynchronous application lifecycle management."""

import asyncio

import pytest

from aura.core.exceptions import (
    ComponentRegistrationError,
    InvalidLifecycleTransitionError,
    LifecycleShutdownError,
    LifecycleStartupError,
)
from aura.core.lifecycle import LifecycleManager, LifecycleState


class FakeComponent:
    """Test component that records lifecycle operations."""

    def __init__(
        self,
        name: str,
        events: list[str],
        *,
        start_error: Exception | None = None,
        stop_error: Exception | None = None,
    ) -> None:
        self.name = name
        self.events = events
        self.start_error = start_error
        self.stop_error = stop_error

    async def start(self) -> None:
        self.events.append(f"{self.name}.start")

        if self.start_error is not None:
            raise self.start_error

    async def stop(self) -> None:
        self.events.append(f"{self.name}.stop")

        if self.stop_error is not None:
            raise self.stop_error


def test_initial_lifecycle_state() -> None:
    manager = LifecycleManager()

    assert manager.state is LifecycleState.CREATED
    assert manager.state == "created"
    assert manager.component_names == ()
    assert manager.active_component_names == ()


def test_register_component() -> None:
    manager = LifecycleManager()
    component = FakeComponent("database", [])

    manager.register(component)

    assert manager.component_names == ("database",)


def test_register_rejects_duplicate_component_names() -> None:
    manager = LifecycleManager()

    manager.register(FakeComponent("database", []))

    with pytest.raises(ComponentRegistrationError):
        manager.register(FakeComponent("database", []))


@pytest.mark.parametrize("name", ["", " ", "\t"])
def test_register_rejects_empty_component_names(name: str) -> None:
    manager = LifecycleManager()

    with pytest.raises(ComponentRegistrationError):
        manager.register(FakeComponent(name, []))


def test_register_rejects_synchronous_lifecycle_methods() -> None:
    class SynchronousComponent:
        name = "synchronous"

        def start(self) -> None:
            pass

        def stop(self) -> None:
            pass

    manager = LifecycleManager()

    with pytest.raises(ComponentRegistrationError):
        manager.register(SynchronousComponent())


@pytest.mark.asyncio
async def test_components_start_in_registration_order() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    manager.register(FakeComponent("configuration", events))
    manager.register(FakeComponent("database", events))
    manager.register(FakeComponent("event_bus", events))

    await manager.start()

    assert manager.state is LifecycleState.RUNNING
    assert events == [
        "configuration.start",
        "database.start",
        "event_bus.start",
    ]
    assert manager.active_component_names == (
        "configuration",
        "database",
        "event_bus",
    )


@pytest.mark.asyncio
async def test_components_stop_in_reverse_registration_order() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    manager.register(FakeComponent("configuration", events))
    manager.register(FakeComponent("database", events))
    manager.register(FakeComponent("event_bus", events))

    await manager.start()
    await manager.shutdown()

    assert manager.state is LifecycleState.STOPPED

    assert events == [
        "configuration.start",
        "database.start",
        "event_bus.start",
        "event_bus.stop",
        "database.stop",
        "configuration.stop",
    ]

    assert manager.active_component_names == ()


@pytest.mark.asyncio
async def test_shutdown_before_start_transitions_to_stopped() -> None:
    manager = LifecycleManager()

    await manager.shutdown()

    assert manager.state is LifecycleState.STOPPED


@pytest.mark.asyncio
async def test_empty_manager_can_start_and_stop() -> None:
    manager = LifecycleManager()

    await manager.start()

    assert manager.state is LifecycleState.RUNNING

    await manager.shutdown()

    assert manager.state is LifecycleState.STOPPED


@pytest.mark.asyncio
async def test_shutdown_is_idempotent_after_stopped() -> None:
    manager = LifecycleManager()

    await manager.start()
    await manager.shutdown()
    await manager.shutdown()

    assert manager.state is LifecycleState.STOPPED


@pytest.mark.asyncio
async def test_invalid_lifecycle_operations_are_rejected() -> None:
    manager = LifecycleManager()

    await manager.start()

    with pytest.raises(InvalidLifecycleTransitionError):
        await manager.start()

    with pytest.raises(InvalidLifecycleTransitionError):
        manager.register(FakeComponent("late_component", []))

    await manager.shutdown()

    with pytest.raises(InvalidLifecycleTransitionError):
        await manager.start()


@pytest.mark.asyncio
async def test_startup_failure_rolls_back_attempted_components() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    manager.register(FakeComponent("configuration", events))
    manager.register(
        FakeComponent(
            "database",
            events,
            start_error=RuntimeError("Database initialization failed"),
        )
    )

    with pytest.raises(LifecycleStartupError) as captured:
        await manager.start()

    error = captured.value

    assert error.component_name == "database"
    assert isinstance(error.cause, RuntimeError)
    assert error.cleanup_errors == ()

    assert events == [
        "configuration.start",
        "database.start",
        "database.stop",
        "configuration.stop",
    ]

    assert manager.state is LifecycleState.FAILED
    assert manager.active_component_names == ()


@pytest.mark.asyncio
async def test_failed_startup_rollback_can_be_retried() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    database = FakeComponent(
        "database",
        events,
        start_error=RuntimeError("Database startup failed"),
        stop_error=RuntimeError("Database cleanup failed"),
    )

    manager.register(FakeComponent("configuration", events))
    manager.register(database)

    with pytest.raises(LifecycleStartupError) as captured:
        await manager.start()

    assert len(captured.value.cleanup_errors) == 1
    assert manager.pending_cleanup_component_names == ("configuration", "database")
    assert manager.state is LifecycleState.FAILED

    database.stop_error = None

    await manager.shutdown()

    assert manager.state is LifecycleState.STOPPED
    assert manager.pending_cleanup_component_names == ()

    assert events == [
        "configuration.start",
        "database.start",
        "database.stop",
        "database.stop",
        "configuration.stop",
    ]


@pytest.mark.asyncio
async def test_shutdown_preserves_dependencies_when_component_stop_fails() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    manager.register(FakeComponent("configuration", events))
    manager.register(
        FakeComponent(
            "database",
            events,
            stop_error=RuntimeError("Database cleanup failed"),
        )
    )
    manager.register(FakeComponent("event_bus", events))

    await manager.start()

    with pytest.raises(LifecycleShutdownError) as captured:
        await manager.shutdown()

    assert len(captured.value.cleanup_errors) == 1
    assert captured.value.cleanup_errors[0][0] == "database"
    assert events[-2:] == ["event_bus.stop", "database.stop"]

    # Configuration is a dependency of the database and must remain available.
    assert "configuration.stop" not in events
    assert manager.state is LifecycleState.FAILED
    assert manager.pending_cleanup_component_names == ("configuration", "database")


@pytest.mark.asyncio
async def test_shutdown_failure_can_be_retried() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    database = FakeComponent(
        "database",
        events,
        stop_error=RuntimeError("Temporary database cleanup failure"),
    )

    manager.register(FakeComponent("configuration", events))
    manager.register(database)

    await manager.start()

    with pytest.raises(LifecycleShutdownError):
        await manager.shutdown()

    assert "configuration.stop" not in events
    assert manager.pending_cleanup_component_names == ("configuration", "database")

    database.stop_error = None

    await manager.shutdown()

    assert manager.state is LifecycleState.STOPPED
    assert manager.pending_cleanup_component_names == ()

    # Configuration must not be stopped a second time.
    assert events.count("configuration.stop") == 1
    assert events.count("database.stop") == 2


@pytest.mark.asyncio
async def test_startup_cancellation_rolls_back_attempted_components() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    class CancelledComponent(FakeComponent):
        async def start(self) -> None:
            self.events.append(f"{self.name}.start")
            raise asyncio.CancelledError

    manager.register(FakeComponent("configuration", events))
    manager.register(CancelledComponent("database", events))

    with pytest.raises(asyncio.CancelledError):
        await manager.start()

    assert events == [
        "configuration.start",
        "database.start",
        "database.stop",
        "configuration.stop",
    ]

    assert manager.state is LifecycleState.FAILED

    await manager.shutdown()

    assert manager.state is LifecycleState.STOPPED


@pytest.mark.asyncio
async def test_shutdown_cancellation_preserves_dependencies() -> None:
    manager = LifecycleManager()
    events: list[str] = []

    class CancelledStopComponent(FakeComponent):
        async def stop(self) -> None:
            self.events.append(f"{self.name}.stop")
            raise asyncio.CancelledError

    manager.register(FakeComponent("configuration", events))
    manager.register(CancelledStopComponent("database", events))
    manager.register(FakeComponent("event_bus", events))

    await manager.start()

    with pytest.raises(asyncio.CancelledError):
        await manager.shutdown()

    assert events[-2:] == ["event_bus.stop", "database.stop"]
    assert "configuration.stop" not in events
    assert manager.pending_cleanup_component_names == ("configuration", "database")

    assert manager.state is LifecycleState.FAILED


@pytest.mark.asyncio
async def test_startup_rollback_preserves_dependencies_when_cleanup_fails() -> None:
    manager = LifecycleManager()
    events: list[str] = []
    database = FakeComponent(
        "database",
        events,
        start_error=RuntimeError("Database startup failed"),
        stop_error=RuntimeError("Database rollback failed"),
    )

    manager.register(FakeComponent("configuration", events))
    manager.register(database)

    with pytest.raises(LifecycleStartupError) as captured:
        await manager.start()

    assert captured.value.component_name == "database"
    assert len(captured.value.cleanup_errors) == 1
    assert events == [
        "configuration.start",
        "database.start",
        "database.stop",
    ]
    assert manager.pending_cleanup_component_names == ("configuration", "database")

    database.stop_error = None
    await manager.shutdown()

    assert events[-2:] == ["database.stop", "configuration.stop"]
    assert manager.state is LifecycleState.STOPPED
    assert manager.pending_cleanup_component_names == ()
