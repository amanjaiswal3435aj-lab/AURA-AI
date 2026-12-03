"""Integration tests for TaskManager session and application ownership."""

import asyncio
import logging
from uuid import uuid4

import pytest
import pytest_asyncio

from aura.core.application import Application
from aura.core.config import Settings
from aura.core.event_bus import EventBus
from aura.core.exceptions import SessionNotFoundError, TaskManagerStateError
from aura.core.session_manager import SessionManager, SessionManagerStatus
from aura.core.task import TaskStatus
from aura.core.task_manager import TaskManager, TaskManagerStatus, TaskShutdownPolicy


async def noop_operation() -> str:
    """Return a successful result for integration tests."""
    return "done"


@pytest_asyncio.fixture
async def integrated_managers():
    """Start EventBus, SessionManager, and TaskManager in dependency order."""
    event_bus = EventBus()
    await event_bus.start()
    session_manager = SessionManager(event_bus)
    await session_manager.start()
    task_manager = TaskManager(
        event_bus,
        session_manager,
        max_concurrent_tasks=2,
        max_pending_tasks=10,
    )
    await task_manager.start()
    try:
        yield event_bus, session_manager, task_manager
    finally:
        if task_manager.status in (TaskManagerStatus.RUNNING, TaskManagerStatus.STOPPING):
            await task_manager.stop()
        if session_manager.status is SessionManagerStatus.RUNNING:
            await session_manager.stop()
        if event_bus.state.value == "running":
            await event_bus.stop()


@pytest.mark.asyncio
async def test_task_manager_requires_running_session_manager() -> None:
    """TaskManager cannot start before its session dependency."""
    event_bus = EventBus()
    await event_bus.start()
    session_manager = SessionManager(event_bus)
    task_manager = TaskManager(event_bus, session_manager)

    try:
        with pytest.raises(TaskManagerStateError, match="Session Manager"):
            await task_manager.start()
        assert task_manager.status is TaskManagerStatus.CREATED
    finally:
        await task_manager.stop()
        await event_bus.stop()


@pytest.mark.asyncio
async def test_submit_task_rejects_unknown_session(integrated_managers) -> None:
    """A session-scoped task must reference an existing active session."""
    _, _, manager = integrated_managers

    with pytest.raises(SessionNotFoundError):
        await manager.submit_task("orphan", noop_operation, session_id=uuid4())


@pytest.mark.asyncio
async def test_submit_task_rejects_closed_session(integrated_managers) -> None:
    """A closed session cannot accept new tasks."""
    _, sessions, manager = integrated_managers
    session = await sessions.create_session()
    await sessions.close_session(session.session_id)

    with pytest.raises(SessionNotFoundError):
        await manager.submit_task(
            "closed-session-task", noop_operation, session_id=session.session_id
        )


@pytest.mark.asyncio
async def test_closing_session_cancels_its_running_and_pending_tasks() -> None:
    """Session closure cancels both active and queued work belonging to it."""
    event_bus = EventBus()
    await event_bus.start()
    sessions = SessionManager(event_bus)
    await sessions.start()
    manager = TaskManager(event_bus, sessions, max_concurrent_tasks=1, max_pending_tasks=5)
    await manager.start()

    started = asyncio.Event()
    cleanup = asyncio.Event()
    release = asyncio.Event()
    pending_started = asyncio.Event()
    session = await sessions.create_session()

    async def running_operation() -> None:
        started.set()
        try:
            await release.wait()
        finally:
            cleanup.set()

    async def pending_operation() -> None:
        pending_started.set()

    try:
        running = await manager.submit_task(
            "running-session-task", running_operation, session_id=session.session_id
        )
        await asyncio.wait_for(started.wait(), timeout=2)
        pending = await manager.submit_task(
            "pending-session-task", pending_operation, session_id=session.session_id
        )

        await asyncio.wait_for(sessions.close_session(session.session_id), timeout=3)
        running_terminal, pending_terminal = await asyncio.gather(
            manager.wait_for_task(running.task_id),
            manager.wait_for_task(pending.task_id),
        )

        assert running_terminal.status is TaskStatus.CANCELLED
        assert pending_terminal.status is TaskStatus.CANCELLED
        assert cleanup.is_set()
        assert not pending_started.is_set()
    finally:
        release.set()
        if manager.status in (TaskManagerStatus.RUNNING, TaskManagerStatus.STOPPING):
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)
        if sessions.status is SessionManagerStatus.RUNNING:
            await sessions.stop()
        if event_bus.state.value == "running":
            await event_bus.stop()


@pytest.mark.asyncio
async def test_closing_one_session_does_not_cancel_another_session() -> None:
    """Session closure is isolated to tasks carrying that session ID."""
    event_bus = EventBus()
    await event_bus.start()
    sessions = SessionManager(event_bus)
    await sessions.start()
    manager = TaskManager(event_bus, sessions, max_concurrent_tasks=2, max_pending_tasks=5)
    await manager.start()

    release = asyncio.Event()
    started_a = asyncio.Event()
    started_b = asyncio.Event()
    session_a = await sessions.create_session()
    session_b = await sessions.create_session()

    async def operation(started: asyncio.Event) -> str:
        started.set()
        await release.wait()
        return "finished"

    try:

        async def operation_a() -> str:
            return await operation(started_a)

        async def operation_b() -> str:
            return await operation(started_b)

        task_a = await manager.submit_task(
            "session-a", operation_a, session_id=session_a.session_id
        )
        task_b = await manager.submit_task(
            "session-b", operation_b, session_id=session_b.session_id
        )
        await asyncio.wait_for(asyncio.gather(started_a.wait(), started_b.wait()), timeout=2)

        await sessions.close_session(session_a.session_id)
        cancelled_a = await manager.wait_for_task(task_a.task_id)
        assert cancelled_a.status is TaskStatus.CANCELLED
        assert (await manager.get_task(task_b.task_id)).status is TaskStatus.RUNNING

        release.set()
        completed_b = await manager.wait_for_task(task_b.task_id)
        assert completed_b.status is TaskStatus.COMPLETED
    finally:
        release.set()
        if manager.status in (TaskManagerStatus.RUNNING, TaskManagerStatus.STOPPING):
            await manager.stop()
        if sessions.status is SessionManagerStatus.RUNNING:
            await sessions.stop()
        if event_bus.state.value == "running":
            await event_bus.stop()


@pytest.mark.asyncio
async def test_unscoped_task_is_not_cancelled_when_session_closes(integrated_managers) -> None:
    """Closing a session does not affect tasks without a session association."""
    _, sessions, manager = integrated_managers
    session = await sessions.create_session()
    started = asyncio.Event()
    release = asyncio.Event()

    async def unscoped_operation() -> str:
        started.set()
        await release.wait()
        return "unscoped-finished"

    task = await manager.submit_task("unscoped", unscoped_operation)
    await asyncio.wait_for(started.wait(), timeout=2)
    await sessions.close_session(session.session_id)

    try:
        assert (await manager.get_task(task.task_id)).status is TaskStatus.RUNNING
    finally:
        release.set()

    terminal = await manager.wait_for_task(task.task_id)
    assert terminal.status is TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_task_manager_unsubscribes_from_session_events_on_shutdown(
    integrated_managers,
) -> None:
    """TaskManager removes its SessionClosed subscription during shutdown."""
    event_bus, sessions, manager = integrated_managers
    subscription_count = event_bus.subscription_count
    assert subscription_count >= 1

    await manager.stop()

    assert manager.status is TaskManagerStatus.STOPPED
    assert event_bus.subscription_count == subscription_count - 1

    # Closing a session after TaskManager shutdown is safe; no manager callback
    # remains subscribed and the manager's retained task history is readable.
    session = await sessions.create_session()
    await sessions.close_session(session.session_id)


@pytest.mark.asyncio
async def test_application_registers_and_orders_task_manager(tmp_path) -> None:
    """Application owns one TaskManager and starts/stops it in dependency order."""
    settings = Settings(environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("aura.integration.task-manager"))

    assert app.task_manager is app.resolve_service(TaskManager)

    await app.start()
    try:
        assert app.task_manager.status is TaskManagerStatus.RUNNING
        assert app.session_manager.status is SessionManagerStatus.RUNNING
        session = await app.session_manager.create_session()

        task = await app.task_manager.submit_task(
            "application-owned", noop_operation, session_id=session.session_id
        )
        terminal = await app.task_manager.wait_for_task(task.task_id)
        assert terminal.status is TaskStatus.COMPLETED
        assert await app.task_manager.get_task_result(task.task_id) == "done"
    finally:
        await app.shutdown()

    assert app.task_manager.status is TaskManagerStatus.STOPPED
    assert app.session_manager.status is SessionManagerStatus.STOPPED
