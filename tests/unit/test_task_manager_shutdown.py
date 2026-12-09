"""Tests for bounded and retryable TaskManager shutdown."""

import asyncio
import math

import pytest

from aura.core.event_bus import EventBus
from aura.core.exceptions import (
    InvalidTaskDefinitionError,
    TaskManagerStateError,
)
from aura.core.task import TaskStatus
from aura.core.task_manager import TaskManager, TaskShutdownPolicy


@pytest.mark.asyncio
async def test_drain_shutdown_timeout_is_retryable() -> None:
    event_bus = EventBus()
    await event_bus.start()

    manager = TaskManager(event_bus, shutdown_timeout_seconds=0.05)
    await manager.start()

    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_operation() -> str:
        started.set()
        await release.wait()
        return "completed"

    try:
        task = await manager.submit_task("blocking", blocking_operation)
        await asyncio.wait_for(started.wait(), timeout=2)

        with pytest.raises(TaskManagerStateError):
            await manager.stop(policy=TaskShutdownPolicy.DRAIN)

        assert manager.status.name == "STOPPING"

        release.set()
        await manager.stop(policy=TaskShutdownPolicy.DRAIN)

        assert manager.status.name == "STOPPED"
        assert (await manager.get_task(task.task_id)).status is TaskStatus.COMPLETED
    finally:
        release.set()
        if manager.status.name != "STOPPED":
            await manager.stop(policy=TaskShutdownPolicy.DRAIN)
        await event_bus.stop()


@pytest.mark.asyncio
async def test_shutdown_retry_rejects_a_different_policy() -> None:
    event_bus = EventBus()
    await event_bus.start()

    manager = TaskManager(event_bus, shutdown_timeout_seconds=0.05)
    await manager.start()

    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_operation() -> str:
        started.set()
        await release.wait()
        return "completed"

    try:
        await manager.submit_task("blocking", blocking_operation)
        await asyncio.wait_for(started.wait(), timeout=2)

        with pytest.raises(TaskManagerStateError):
            await manager.stop(policy=TaskShutdownPolicy.DRAIN)

        with pytest.raises(TaskManagerStateError):
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)
    finally:
        release.set()
        if manager.status.name != "STOPPED":
            await manager.stop(policy=TaskShutdownPolicy.DRAIN)
        await event_bus.stop()


@pytest.mark.parametrize(
    "timeout",
    [0, -1, math.inf, -math.inf, math.nan, True, "1"],
)
def test_shutdown_timeout_must_be_finite_and_positive(timeout) -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        TaskManager(EventBus(), shutdown_timeout_seconds=timeout)


@pytest.mark.asyncio
async def test_cancel_pending_shutdown_timeout_is_retryable() -> None:
    event_bus = EventBus()
    await event_bus.start()

    manager = TaskManager(
        event_bus,
        max_concurrent_tasks=1,
        shutdown_timeout_seconds=0.05,
    )
    await manager.start()

    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_operation() -> str:
        started.set()
        await release.wait()
        return "completed"

    async def pending_operation() -> str:
        return "should not run"

    try:
        running = await manager.submit_task("running", blocking_operation)
        await asyncio.wait_for(started.wait(), timeout=2)

        pending = await manager.submit_task("pending", pending_operation)

        with pytest.raises(TaskManagerStateError):
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_PENDING)

        assert manager.status.name == "STOPPING"

        release.set()
        await manager.stop(policy=TaskShutdownPolicy.CANCEL_PENDING)

        assert manager.status.name == "STOPPED"
        assert (await manager.get_task(running.task_id)).status is TaskStatus.COMPLETED
        assert (await manager.get_task(pending.task_id)).status is TaskStatus.CANCELLED
    finally:
        release.set()
        if manager.status.name != "STOPPED":
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_PENDING)
        await event_bus.stop()


@pytest.mark.asyncio
async def test_cancel_all_shutdown_timeout_is_retryable() -> None:
    event_bus = EventBus()
    await event_bus.start()

    manager = TaskManager(event_bus, shutdown_timeout_seconds=0.05)
    await manager.start()

    started = asyncio.Event()
    cancellation_received = asyncio.Event()
    release = asyncio.Event()

    async def cancellation_resistant_operation() -> str:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancellation_received.set()
            await release.wait()
        return "finished"

    try:
        task = await manager.submit_task(
            "cancellation-resistant",
            cancellation_resistant_operation,
        )
        await asyncio.wait_for(started.wait(), timeout=2)

        with pytest.raises(TaskManagerStateError):
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)

        await asyncio.wait_for(cancellation_received.wait(), timeout=2)
        assert manager.status.name == "STOPPING"

        release.set()
        await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)

        assert manager.status.name == "STOPPED"
        assert (await manager.get_task(task.task_id)).status in (
            TaskStatus.COMPLETED,
            TaskStatus.CANCELLED,
        )
    finally:
        release.set()
        if manager.status.name != "STOPPED":
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)
        await event_bus.stop()


@pytest.mark.asyncio
async def test_shutdown_recovers_after_unexpected_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    event_bus = EventBus()
    await event_bus.start()

    manager = TaskManager(event_bus)
    await manager.start()

    original_cancel_all = manager._cancel_all_tasks_for_shutdown
    attempts = 0

    async def fail_once() -> None:
        nonlocal attempts
        attempts += 1

        if attempts == 1:
            raise RuntimeError("simulated shutdown failure")

        await original_cancel_all()

    monkeypatch.setattr(
        manager,
        "_cancel_all_tasks_for_shutdown",
        fail_once,
    )

    try:
        with pytest.raises(
            RuntimeError,
            match="simulated shutdown failure",
        ):
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)

        assert manager.status.name == "STOPPING"

        await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)

        assert manager.status.name == "STOPPED"
        assert attempts == 2

    finally:
        if manager.status.name != "STOPPED":
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)

        await event_bus.stop()
