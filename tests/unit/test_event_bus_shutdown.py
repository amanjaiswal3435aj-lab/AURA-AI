"""Regression tests for bounded EventBus shutdown."""

import asyncio
from dataclasses import dataclass

import pytest

from aura.core.event_bus import EventBus, EventBusState
from aura.core.events import Event
from aura.core.exceptions import EventBusStateError


@dataclass(frozen=True, slots=True)
class ShutdownProbeEvent(Event):
    message: str


def test_event_bus_rejects_invalid_shutdown_timeout() -> None:
    with pytest.raises(ValueError, match="finite positive number"):
        EventBus(shutdown_timeout_seconds=0)

    with pytest.raises(ValueError, match="finite positive number"):
        EventBus(shutdown_timeout_seconds=float("inf"))

    with pytest.raises(ValueError, match="finite positive number"):
        EventBus(shutdown_timeout_seconds=float("nan"))


@pytest.mark.asyncio
async def test_event_bus_shutdown_timeout_is_retryable() -> None:
    bus = EventBus(shutdown_timeout_seconds=0.01)
    await bus.start()

    # Simulate a publication that has been registered by publish().
    bus._active_publications = 1
    bus._drained.clear()

    with pytest.raises(EventBusStateError, match="timed out"):
        await bus.stop()

    assert bus.state is EventBusState.STOPPING
    assert bus.active_publications == 1

    bus._active_publications = 0
    bus._drained.set()

    await bus.stop()

    assert bus.state is EventBusState.STOPPED
    assert bus.active_publications == 0


@pytest.mark.asyncio
async def test_event_bus_shutdown_succeeds_when_already_drained() -> None:
    bus = EventBus(shutdown_timeout_seconds=0.1)
    await bus.start()

    await bus.stop()

    assert bus.state is EventBusState.STOPPED


@pytest.mark.asyncio
async def test_event_bus_shutdown_waits_for_real_handler_and_can_retry() -> None:
    bus = EventBus(shutdown_timeout_seconds=0.05)
    await bus.start()

    handler_started = asyncio.Event()
    release_handler = asyncio.Event()

    async def blocking_handler(event: ShutdownProbeEvent) -> None:
        handler_started.set()
        await release_handler.wait()

    async def another_handler(event: ShutdownProbeEvent) -> None:
        pass

    subscription = bus.subscribe(ShutdownProbeEvent, blocking_handler)

    publish_task = asyncio.create_task(bus.publish(ShutdownProbeEvent(message="shutdown-test")))

    try:
        await asyncio.wait_for(handler_started.wait(), timeout=2)

        # Shutdown must time out while the real handler is blocked.
        with pytest.raises(EventBusStateError, match="timed out"):
            await bus.stop()

        assert bus.state is EventBusState.STOPPING
        assert bus.active_publications == 1
        assert bus.subscription_count == 1

        # New publications and subscriptions must be rejected.
        with pytest.raises(EventBusStateError):
            await bus.publish(ShutdownProbeEvent(message="rejected"))

        with pytest.raises(EventBusStateError):
            bus.subscribe(ShutdownProbeEvent, another_handler)

        # Release the real handler and let its publication drain.
        release_handler.set()

        result = await asyncio.wait_for(publish_task, timeout=2)
        assert result == 1

        assert bus.active_publications == 0

        # Retrying shutdown must now succeed.
        await bus.stop()

        assert bus.state is EventBusState.STOPPED
        assert bus.active_publications == 0
        assert bus.subscription_count == 0

    finally:
        release_handler.set()

        if not publish_task.done():
            await asyncio.wait_for(publish_task, timeout=2)

        if bus.state is not EventBusState.STOPPED:
            await bus.stop()

    assert subscription.subscription_id is not None
