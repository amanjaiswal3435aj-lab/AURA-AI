"""Tests for the asynchronous AURA AI event bus."""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest

from aura.core.event_bus import EventBus, EventBusState
from aura.core.events import Event
from aura.core.exceptions import (
    DuplicateEventSubscriptionError,
    EventBusStateError,
    EventDispatchError,
    EventSubscriptionError,
)


@dataclass(frozen=True, slots=True)
class DatabaseConnected(Event):
    database_name: str


@dataclass(frozen=True, slots=True)
class DatabaseDisconnected(Event):
    database_name: str


@dataclass(frozen=True, slots=True)
class ApplicationEvent(Event):
    message: str


def test_event_bus_initial_state() -> None:
    bus = EventBus()

    assert bus.name == "event_bus"
    assert bus.state is EventBusState.CREATED
    assert bus.subscription_count == 0
    assert bus.active_publications == 0


@pytest.mark.asyncio
async def test_start_activates_event_bus() -> None:
    bus = EventBus()

    await bus.start()

    assert bus.state is EventBusState.RUNNING


@pytest.mark.asyncio
async def test_start_rejects_duplicate_startup() -> None:
    bus = EventBus()
    await bus.start()

    with pytest.raises(EventBusStateError):
        await bus.start()


@pytest.mark.asyncio
async def test_publish_rejects_non_event_objects() -> None:
    bus = EventBus()
    await bus.start()

    with pytest.raises(TypeError):
        await bus.publish(object())  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_publish_rejected_before_start() -> None:
    bus = EventBus()

    with pytest.raises(EventBusStateError):
        await bus.publish(DatabaseConnected(database_name="primary"))


@pytest.mark.asyncio
async def test_publish_rejected_after_shutdown() -> None:
    bus = EventBus()
    await bus.start()
    await bus.stop()

    with pytest.raises(EventBusStateError):
        await bus.publish(DatabaseConnected(database_name="primary"))


def test_subscribe_rejects_non_event_type() -> None:
    bus = EventBus()

    async def handler(event: DatabaseConnected) -> None:
        pass

    with pytest.raises(EventSubscriptionError):
        bus.subscribe(str, handler)  # type: ignore[arg-type]


def test_subscribe_rejects_synchronous_handler() -> None:
    bus = EventBus()

    def handler(event: DatabaseConnected) -> None:
        pass

    with pytest.raises(EventSubscriptionError):
        bus.subscribe(DatabaseConnected, handler)


def test_duplicate_subscription_is_rejected() -> None:
    bus = EventBus()

    async def handler(event: DatabaseConnected) -> None:
        pass

    bus.subscribe(DatabaseConnected, handler)

    with pytest.raises(DuplicateEventSubscriptionError):
        bus.subscribe(DatabaseConnected, handler)


def test_different_event_types_can_use_same_handler() -> None:
    bus = EventBus()

    async def handler(event: Event) -> None:
        pass

    first = bus.subscribe(DatabaseConnected, handler)
    second = bus.subscribe(DatabaseDisconnected, handler)

    assert first.subscription_id != second.subscription_id
    assert bus.subscription_count == 2


def test_subscribe_supports_async_callable_objects() -> None:
    bus = EventBus()

    class Handler:
        async def __call__(self, event: DatabaseConnected) -> None:
            pass

    subscription = bus.subscribe(DatabaseConnected, Handler())

    assert subscription.event_type is DatabaseConnected


@pytest.mark.asyncio
async def test_publish_delivers_event_to_exact_subscriber() -> None:
    bus = EventBus()
    await bus.start()

    received: list[DatabaseConnected] = []

    async def handler(event: DatabaseConnected) -> None:
        received.append(event)

    bus.subscribe(DatabaseConnected, handler)

    event = DatabaseConnected(database_name="primary")

    result = await bus.publish(event)

    assert result == 1
    assert received == [event]


@pytest.mark.asyncio
async def test_base_event_subscription_receives_subclasses() -> None:
    bus = EventBus()
    await bus.start()

    received: list[Event] = []

    async def handler(event: Event) -> None:
        received.append(event)

    bus.subscribe(Event, handler)

    await bus.publish(DatabaseConnected(database_name="primary"))
    await bus.publish(DatabaseDisconnected(database_name="primary"))
    await bus.publish(ApplicationEvent(message="ready"))

    assert len(received) == 3


@pytest.mark.asyncio
async def test_specific_subscription_ignores_unrelated_events() -> None:
    bus = EventBus()
    await bus.start()

    received: list[DatabaseConnected] = []

    async def handler(event: DatabaseConnected) -> None:
        received.append(event)

    bus.subscribe(DatabaseConnected, handler)

    await bus.publish(DatabaseDisconnected(database_name="primary"))

    assert received == []


@pytest.mark.asyncio
async def test_handlers_execute_in_subscription_order() -> None:
    bus = EventBus()
    await bus.start()

    events: list[str] = []

    async def first(event: ApplicationEvent) -> None:
        events.append("first")

    async def second(event: ApplicationEvent) -> None:
        events.append("second")

    async def third(event: ApplicationEvent) -> None:
        events.append("third")

    bus.subscribe(ApplicationEvent, first)
    bus.subscribe(ApplicationEvent, second)
    bus.subscribe(ApplicationEvent, third)

    await bus.publish(ApplicationEvent(message="test"))

    assert events == ["first", "second", "third"]


@pytest.mark.asyncio
async def test_handlers_execute_sequentially() -> None:
    bus = EventBus()
    await bus.start()

    events: list[str] = []

    async def first(event: ApplicationEvent) -> None:
        events.append("first-start")
        await asyncio.sleep(0.01)
        events.append("first-end")

    async def second(event: ApplicationEvent) -> None:
        events.append("second-start")
        events.append("second-end")

    bus.subscribe(ApplicationEvent, first)
    bus.subscribe(ApplicationEvent, second)

    await bus.publish(ApplicationEvent(message="test"))

    assert events == [
        "first-start",
        "first-end",
        "second-start",
        "second-end",
    ]


@pytest.mark.asyncio
async def test_publish_returns_number_of_successful_handlers() -> None:
    bus = EventBus()
    await bus.start()

    async def first(event: ApplicationEvent) -> None:
        pass

    async def second(event: ApplicationEvent) -> None:
        pass

    bus.subscribe(ApplicationEvent, first)
    bus.subscribe(ApplicationEvent, second)

    result = await bus.publish(ApplicationEvent(message="test"))

    assert result == 2


@pytest.mark.asyncio
async def test_publish_without_subscribers_returns_zero() -> None:
    bus = EventBus()
    await bus.start()

    result = await bus.publish(ApplicationEvent(message="test"))

    assert result == 0


@pytest.mark.asyncio
async def test_handler_failure_does_not_skip_remaining_handlers() -> None:
    bus = EventBus()
    await bus.start()

    events: list[str] = []

    async def first(event: ApplicationEvent) -> None:
        events.append("first")
        raise RuntimeError("First handler failed")

    async def second(event: ApplicationEvent) -> None:
        events.append("second")

    bus.subscribe(ApplicationEvent, first)
    bus.subscribe(ApplicationEvent, second)

    with pytest.raises(EventDispatchError) as captured:
        await bus.publish(ApplicationEvent(message="test"))

    assert events == ["first", "second"]
    assert len(captured.value.failures) == 1
    assert isinstance(captured.value.failures[0][1], RuntimeError)


@pytest.mark.asyncio
async def test_multiple_handler_failures_are_aggregated() -> None:
    bus = EventBus()
    await bus.start()

    async def first(event: ApplicationEvent) -> None:
        raise ValueError("First failure")

    async def second(event: ApplicationEvent) -> None:
        raise RuntimeError("Second failure")

    bus.subscribe(ApplicationEvent, first)
    bus.subscribe(ApplicationEvent, second)

    with pytest.raises(EventDispatchError) as captured:
        await bus.publish(ApplicationEvent(message="test"))

    assert len(captured.value.failures) == 2
    assert captured.value.event_type is ApplicationEvent


def test_unsubscribe_removes_registered_handler() -> None:
    bus = EventBus()

    async def handler(event: ApplicationEvent) -> None:
        pass

    subscription = bus.subscribe(ApplicationEvent, handler)

    assert bus.unsubscribe(subscription.subscription_id) is True
    assert bus.subscription_count == 0


def test_unsubscribe_unknown_id_returns_false() -> None:
    bus = EventBus()

    assert bus.unsubscribe(Event().event_id) is False


@pytest.mark.asyncio
async def test_unsubscribe_prevents_future_delivery() -> None:
    bus = EventBus()
    await bus.start()

    received: list[str] = []

    async def handler(event: ApplicationEvent) -> None:
        received.append(event.message)

    subscription = bus.subscribe(ApplicationEvent, handler)

    bus.unsubscribe(subscription.subscription_id)

    await bus.publish(ApplicationEvent(message="test"))

    assert received == []


@pytest.mark.asyncio
async def test_unsubscribe_does_not_modify_active_publication_snapshot() -> None:
    bus = EventBus()
    await bus.start()

    handler_started = asyncio.Event()
    release_handler = asyncio.Event()
    received: list[str] = []

    async def handler(event: ApplicationEvent) -> None:
        handler_started.set()
        await release_handler.wait()
        received.append(event.message)

    subscription = bus.subscribe(ApplicationEvent, handler)

    publication = asyncio.create_task(bus.publish(ApplicationEvent(message="snapshot")))

    await handler_started.wait()

    assert bus.unsubscribe(subscription.subscription_id) is True

    release_handler.set()
    await publication

    assert received == ["snapshot"]


@pytest.mark.asyncio
async def test_stop_before_start_transitions_to_stopped() -> None:
    bus = EventBus()

    await bus.stop()

    assert bus.state is EventBusState.STOPPED


@pytest.mark.asyncio
async def test_stop_is_idempotent() -> None:
    bus = EventBus()
    await bus.start()

    await bus.stop()
    await bus.stop()

    assert bus.state is EventBusState.STOPPED


@pytest.mark.asyncio
async def test_subscribe_rejected_during_shutdown() -> None:
    bus = EventBus()
    await bus.start()
    await bus.stop()

    async def handler(event: ApplicationEvent) -> None:
        pass

    with pytest.raises(EventBusStateError):
        bus.subscribe(ApplicationEvent, handler)


@pytest.mark.asyncio
async def test_stop_waits_for_active_publications() -> None:
    bus = EventBus()
    await bus.start()

    handler_started = asyncio.Event()
    release_handler = asyncio.Event()

    async def handler(event: ApplicationEvent) -> None:
        handler_started.set()
        await release_handler.wait()

    bus.subscribe(ApplicationEvent, handler)

    publication = asyncio.create_task(bus.publish(ApplicationEvent(message="active")))

    await handler_started.wait()

    shutdown = asyncio.create_task(bus.stop())

    await asyncio.sleep(0)

    assert bus.state is EventBusState.STOPPING
    assert not shutdown.done()

    release_handler.set()

    await publication
    await shutdown

    assert bus.state is EventBusState.STOPPED
    assert bus.active_publications == 0


@pytest.mark.asyncio
async def test_publication_rejected_after_shutdown_begins() -> None:
    bus = EventBus()
    await bus.start()

    handler_started = asyncio.Event()
    release_handler = asyncio.Event()

    async def handler(event: ApplicationEvent) -> None:
        handler_started.set()
        await release_handler.wait()

    bus.subscribe(ApplicationEvent, handler)

    publication = asyncio.create_task(bus.publish(ApplicationEvent(message="active")))

    await handler_started.wait()

    shutdown = asyncio.create_task(bus.stop())

    await asyncio.sleep(0)

    with pytest.raises(EventBusStateError):
        await bus.publish(ApplicationEvent(message="late"))

    release_handler.set()

    await publication
    await shutdown


@pytest.mark.asyncio
async def test_publication_cancellation_releases_active_tracking() -> None:
    bus = EventBus()
    await bus.start()

    handler_started = asyncio.Event()
    release_handler = asyncio.Event()

    async def handler(event: ApplicationEvent) -> None:
        handler_started.set()
        await release_handler.wait()

    bus.subscribe(ApplicationEvent, handler)

    publication = asyncio.create_task(bus.publish(ApplicationEvent(message="cancel")))

    await handler_started.wait()

    assert bus.active_publications == 1

    publication.cancel()

    with pytest.raises(asyncio.CancelledError):
        await publication

    assert bus.active_publications == 0

    await bus.stop()

    assert bus.state is EventBusState.STOPPED


@pytest.mark.asyncio
async def test_stop_can_be_retried_after_cancellation() -> None:
    bus = EventBus()
    await bus.start()

    handler_started = asyncio.Event()
    release_handler = asyncio.Event()

    async def handler(event: ApplicationEvent) -> None:
        handler_started.set()
        await release_handler.wait()

    bus.subscribe(ApplicationEvent, handler)

    publication = asyncio.create_task(bus.publish(ApplicationEvent(message="retry")))

    await handler_started.wait()

    shutdown = asyncio.create_task(bus.stop())

    await asyncio.sleep(0)

    shutdown.cancel()

    with pytest.raises(asyncio.CancelledError):
        await shutdown

    assert bus.state is EventBusState.STOPPING

    release_handler.set()
    await publication

    await bus.stop()

    assert bus.state is EventBusState.STOPPED


@pytest.mark.asyncio
async def test_handler_cannot_stop_its_own_event_bus() -> None:
    bus = EventBus()
    await bus.start()

    async def handler(event: ApplicationEvent) -> None:
        with pytest.raises(EventBusStateError):
            await bus.stop()

    bus.subscribe(ApplicationEvent, handler)

    result = await bus.publish(ApplicationEvent(message="test"))

    assert result == 1
    assert bus.state is EventBusState.RUNNING

    await bus.stop()


def test_event_rejects_naive_timestamp() -> None:
    with pytest.raises(ValueError):
        DatabaseConnected(
            database_name="primary",
            occurred_at=datetime(2026, 12, 2),
        )


def test_event_accepts_utc_timestamp() -> None:
    event = DatabaseConnected(
        database_name="primary",
        occurred_at=datetime.now(UTC),
    )

    assert event.occurred_at.tzinfo is UTC
