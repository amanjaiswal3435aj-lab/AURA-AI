"""Unit tests for AURA AI Task Manager."""

import asyncio
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from aura.core.event_bus import EventBus, EventBusState
from aura.core.exceptions import (
    EventDispatchError,
    InvalidTaskDefinitionError,
    TaskCapacityError,
    TaskManagerStateError,
    TaskNotFoundError,
    TaskResultNotAvailableError,
)
from aura.core.task import (
    Task,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
    TaskStarted,
    TaskStatus,
    TaskSubmitted,
)
from aura.core.task_manager import (
    TaskManager,
    TaskManagerStatus,
    TaskShutdownPolicy,
)


async def sample_operation() -> str:
    """Return a sample operation result."""
    return "completed"


@pytest_asyncio.fixture
async def running_manager():
    """Create a running TaskManager and clean up after each test."""
    event_bus = EventBus()
    await event_bus.start()

    manager = TaskManager(event_bus)
    await manager.start()

    try:
        yield manager, event_bus

    finally:
        if manager.status in (
            TaskManagerStatus.RUNNING,
            TaskManagerStatus.STOPPING,
        ):
            await manager.stop()

        if event_bus.state is EventBusState.RUNNING:
            await event_bus.stop()


# ---------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------


@pytest.mark.asyncio
async def test_manager_starts_successfully() -> None:
    event_bus = EventBus()
    await event_bus.start()

    manager = TaskManager(event_bus)
    await manager.start()

    assert manager.status is TaskManagerStatus.RUNNING

    await manager.stop()
    await event_bus.stop()


@pytest.mark.asyncio
async def test_manager_requires_running_event_bus() -> None:
    event_bus = EventBus()
    manager = TaskManager(event_bus)

    with pytest.raises(TaskManagerStateError):
        await manager.start()

    assert manager.status is TaskManagerStatus.CREATED

    await manager.stop()


@pytest.mark.asyncio
async def test_manager_rejects_repeated_start(
    running_manager,
) -> None:
    manager, _ = running_manager

    with pytest.raises(TaskManagerStateError):
        await manager.start()


@pytest.mark.asyncio
async def test_manager_can_stop_before_start() -> None:
    event_bus = EventBus()
    manager = TaskManager(event_bus)

    await manager.stop()

    assert manager.status is TaskManagerStatus.STOPPED


@pytest.mark.asyncio
async def test_manager_stop_is_idempotent(
    running_manager,
) -> None:
    manager, _ = running_manager

    await manager.stop()
    await manager.stop()

    assert manager.status is TaskManagerStatus.STOPPED


@pytest.mark.asyncio
async def test_manager_rejects_submission_before_start() -> None:
    event_bus = EventBus()
    manager = TaskManager(event_bus)

    with pytest.raises(TaskManagerStateError):
        await manager.submit_task("test", sample_operation)

    await manager.stop()


@pytest.mark.asyncio
async def test_manager_rejects_submission_after_shutdown(
    running_manager,
) -> None:
    manager, _ = running_manager

    await manager.stop()

    with pytest.raises(TaskManagerStateError):
        await manager.submit_task("test", sample_operation)


# ---------------------------------------------------------
# Task submission
# ---------------------------------------------------------


@pytest.mark.asyncio
async def test_submit_task_creates_pending_task(
    running_manager,
) -> None:
    manager, _ = running_manager

    task = await manager.submit_task("sample", sample_operation)

    assert isinstance(task, Task)
    assert isinstance(task.task_id, UUID)
    assert task.name == "sample"
    assert task.status is TaskStatus.PENDING
    assert task.session_id is None
    assert task.version == 0
    assert task.created_at.tzinfo is not None


@pytest.mark.asyncio
async def test_submit_task_accepts_session_id(
    running_manager,
) -> None:
    manager, _ = running_manager
    session_id = uuid4()

    task = await manager.submit_task(
        "session-task",
        sample_operation,
        session_id=session_id,
    )

    assert task.session_id == session_id


@pytest.mark.asyncio
async def test_submit_task_generates_unique_ids(
    running_manager,
) -> None:
    manager, _ = running_manager

    tasks = await asyncio.gather(
        *(manager.submit_task(f"task-{index}", sample_operation) for index in range(20))
    )

    task_ids = [task.task_id for task in tasks]

    assert len(task_ids) == len(set(task_ids))
    assert manager.task_count == 20


@pytest.mark.asyncio
async def test_submit_task_publishes_event(
    running_manager,
) -> None:
    manager, event_bus = running_manager
    received_events: list[TaskSubmitted] = []

    async def handler(event: TaskSubmitted) -> None:
        received_events.append(event)

    event_bus.subscribe(TaskSubmitted, handler)

    task = await manager.submit_task("sample", sample_operation)

    assert len(received_events) == 1
    assert received_events[0].task == task


@pytest.mark.asyncio
async def test_submit_task_is_registered_before_event_publication(
    running_manager,
) -> None:
    manager, event_bus = running_manager
    observed_counts: list[int] = []

    async def handler(event: TaskSubmitted) -> None:
        observed_counts.append(manager.task_count)

    event_bus.subscribe(TaskSubmitted, handler)

    await manager.submit_task("sample", sample_operation)

    assert observed_counts == [1]


@pytest.mark.asyncio
async def test_submission_schedules_operation_for_background_execution(
    running_manager,
) -> None:
    """Execute an accepted operation without requiring a manual run call."""
    manager, _ = running_manager
    executed = asyncio.Event()

    async def operation() -> str:
        executed.set()
        return "done"

    submitted = await manager.submit_task("background", operation)
    completed = await manager.wait_for_task(submitted.task_id)

    assert executed.is_set()
    assert completed.status is TaskStatus.COMPLETED
    assert await manager.get_task_result(submitted.task_id) == "done"


@pytest.mark.asyncio
async def test_submit_task_rejects_invalid_name(
    running_manager,
) -> None:
    manager, _ = running_manager

    with pytest.raises(InvalidTaskDefinitionError):
        await manager.submit_task("   ", sample_operation)


@pytest.mark.asyncio
async def test_submit_task_rejects_invalid_session_id(
    running_manager,
) -> None:
    manager, _ = running_manager

    with pytest.raises(InvalidTaskDefinitionError):
        await manager.submit_task(
            "sample",
            sample_operation,
            session_id="invalid",
        )


# ---------------------------------------------------------
# Operation validation
# ---------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    [
        None,
        123,
        "not-callable",
    ],
)
async def test_submit_task_rejects_non_callable_operation(
    running_manager,
    operation,
) -> None:
    manager, _ = running_manager

    with pytest.raises(InvalidTaskDefinitionError):
        await manager.submit_task("invalid", operation)


@pytest.mark.asyncio
async def test_submit_task_rejects_synchronous_operation(
    running_manager,
) -> None:
    manager, _ = running_manager

    def synchronous_operation() -> None:
        return None

    with pytest.raises(InvalidTaskDefinitionError):
        await manager.submit_task("invalid", synchronous_operation)


@pytest.mark.asyncio
async def test_submit_task_rejects_operation_with_required_arguments(
    running_manager,
) -> None:
    manager, _ = running_manager

    async def operation(value: str) -> str:
        return value

    with pytest.raises(InvalidTaskDefinitionError):
        await manager.submit_task("invalid", operation)


@pytest.mark.asyncio
async def test_submit_task_accepts_async_callable_object(
    running_manager,
) -> None:
    manager, _ = running_manager

    class AsyncOperation:
        async def __call__(self) -> str:
            return "completed"

    task = await manager.submit_task(
        "callable-object",
        AsyncOperation(),
    )

    assert task.status is TaskStatus.PENDING


# ---------------------------------------------------------
# Task retrieval and listing
# ---------------------------------------------------------


@pytest.mark.asyncio
async def test_get_task_returns_registered_task(
    running_manager,
) -> None:
    manager, _ = running_manager

    submitted = await manager.submit_task("sample", sample_operation)
    retrieved = await manager.get_task(submitted.task_id)

    assert retrieved == submitted


@pytest.mark.asyncio
async def test_get_task_rejects_unknown_id(
    running_manager,
) -> None:
    manager, _ = running_manager

    with pytest.raises(TaskNotFoundError):
        await manager.get_task(uuid4())


@pytest.mark.asyncio
async def test_get_task_rejects_invalid_id(
    running_manager,
) -> None:
    manager, _ = running_manager

    with pytest.raises(TypeError):
        await manager.get_task("invalid")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_list_tasks_returns_all_tasks(
    running_manager,
) -> None:
    manager, _ = running_manager

    first = await manager.submit_task("first", sample_operation)
    second = await manager.submit_task("second", sample_operation)

    await manager.wait_for_task(first.task_id)
    await manager.wait_for_task(second.task_id)

    tasks = await manager.list_tasks()

    assert tuple(task.task_id for task in tasks) == (first.task_id, second.task_id)
    assert all(task.status is TaskStatus.COMPLETED for task in tasks)


@pytest.mark.asyncio
async def test_list_tasks_filters_by_status(
    running_manager,
) -> None:
    manager, _ = running_manager

    first = await manager.submit_task("first", sample_operation)
    second = await manager.submit_task("second", sample_operation)

    await manager.wait_for_task(first.task_id)
    await manager.wait_for_task(second.task_id)

    completed_tasks = await manager.list_tasks(TaskStatus.COMPLETED)
    pending_tasks = await manager.list_tasks(TaskStatus.PENDING)

    assert tuple(task.task_id for task in completed_tasks) == (
        first.task_id,
        second.task_id,
    )
    assert pending_tasks == ()


@pytest.mark.asyncio
async def test_list_tasks_rejects_invalid_status(
    running_manager,
) -> None:
    manager, _ = running_manager

    with pytest.raises(InvalidTaskDefinitionError):
        await manager.list_tasks("pending")  # type: ignore[arg-type]


# ---------------------------------------------------------
# Manager counters
# ---------------------------------------------------------


@pytest.mark.asyncio
async def test_task_count_tracks_registered_tasks(
    running_manager,
) -> None:
    manager, _ = running_manager

    assert manager.task_count == 0

    await manager.submit_task("first", sample_operation)
    await manager.submit_task("second", sample_operation)

    assert manager.task_count == 2


@pytest.mark.asyncio
async def test_pending_task_count_tracks_waiting_tasks() -> None:
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(event_bus, max_concurrent_tasks=2, max_pending_tasks=5)

    await manager.start()
    running_count = 0
    two_started = asyncio.Event()
    release = asyncio.Event()

    async def blocked_operation() -> None:
        nonlocal running_count
        running_count += 1
        if running_count == 2:
            two_started.set()
        await release.wait()

    try:
        tasks = [
            await manager.submit_task(f"blocked-{index}", blocked_operation) for index in range(3)
        ]

        await two_started.wait()
        assert manager.active_execution_count == 2
        assert manager.pending_task_count == 1

        release.set()
        for task in tasks:
            await manager.wait_for_task(task.task_id)

        assert manager.pending_task_count == 0

    finally:
        release.set()
        await manager.stop()
        await event_bus.stop()


# ---------------------------------------------------------
# Event notification failures
# ---------------------------------------------------------


@pytest.mark.asyncio
async def test_notification_failure_does_not_remove_task(
    running_manager,
) -> None:
    manager, event_bus = running_manager
    submitted_ids: list[UUID] = []

    async def failing_handler(event: TaskSubmitted) -> None:
        submitted_ids.append(event.task.task_id)
        raise ValueError("Notification failure")

    event_bus.subscribe(TaskSubmitted, failing_handler)

    with pytest.raises(EventDispatchError):
        await manager.submit_task("sample", sample_operation)

    assert manager.task_count == 1
    assert manager.active_notifications == 0

    task = await manager.wait_for_task(submitted_ids[0])
    notification_errors = await manager.get_task_notification_errors(submitted_ids[0])

    assert task.status is TaskStatus.COMPLETED
    assert len(notification_errors) == 1
    assert isinstance(notification_errors[0], EventDispatchError)


@pytest.mark.asyncio
async def test_notification_handler_cannot_stop_its_own_manager(
    running_manager,
) -> None:
    manager, event_bus = running_manager

    async def handler(event: TaskSubmitted) -> None:
        await manager.stop()

    event_bus.subscribe(TaskSubmitted, handler)

    with pytest.raises(EventDispatchError) as error:
        await manager.submit_task("sample", sample_operation)

    assert any(
        isinstance(exception, TaskManagerStateError) for _, exception in error.value.failures
    )

    assert manager.status is TaskManagerStatus.RUNNING
    assert manager.active_notifications == 0


# ---------------------------------------------------------
# Shutdown and notification coordination
# ---------------------------------------------------------


@pytest.mark.asyncio
async def test_shutdown_waits_for_active_notifications(
    running_manager,
) -> None:
    manager, event_bus = running_manager

    entered = asyncio.Event()
    release = asyncio.Event()
    submitted_ids: list[UUID] = []

    async def blocking_handler(event: TaskSubmitted) -> None:
        submitted_ids.append(event.task.task_id)
        entered.set()
        await release.wait()

    event_bus.subscribe(TaskSubmitted, blocking_handler)

    submission = asyncio.create_task(manager.submit_task("sample", sample_operation))

    await entered.wait()

    shutdown = asyncio.create_task(manager.stop())

    await asyncio.sleep(0)

    assert manager.status is TaskManagerStatus.STOPPING
    assert not shutdown.done()

    # Reads remain available while shutdown is waiting.
    task = await manager.get_task(submitted_ids[0])

    assert task.status is TaskStatus.PENDING

    release.set()

    await submission
    await shutdown

    assert manager.status is TaskManagerStatus.STOPPED
    assert manager.active_notifications == 0


@pytest.mark.asyncio
async def test_shutdown_rejects_new_submissions_while_stopping(
    running_manager,
) -> None:
    manager, event_bus = running_manager

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocking_handler(event: TaskSubmitted) -> None:
        entered.set()
        await release.wait()

    event_bus.subscribe(TaskSubmitted, blocking_handler)

    submission = asyncio.create_task(manager.submit_task("first", sample_operation))

    await entered.wait()

    shutdown = asyncio.create_task(manager.stop())
    await asyncio.sleep(0)

    with pytest.raises(TaskManagerStateError):
        await manager.submit_task("second", sample_operation)

    release.set()

    await submission
    await shutdown


@pytest.mark.asyncio
async def test_cancelled_submission_releases_notification_tracking(
    running_manager,
) -> None:
    manager, event_bus = running_manager

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocking_handler(event: TaskSubmitted) -> None:
        entered.set()
        await release.wait()

    event_bus.subscribe(TaskSubmitted, blocking_handler)

    submission = asyncio.create_task(manager.submit_task("sample", sample_operation))

    await entered.wait()

    submission.cancel()

    with pytest.raises(asyncio.CancelledError):
        await submission

    assert manager.active_notifications == 0
    assert event_bus.active_publications == 0
    assert manager.task_count == 1

    # The event was cancelled, but registration remains committed.
    release.set()


@pytest.mark.asyncio
async def test_cancelled_shutdown_can_be_retried(
    running_manager,
) -> None:
    manager, event_bus = running_manager

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocking_handler(event: TaskSubmitted) -> None:
        entered.set()
        await release.wait()

    event_bus.subscribe(TaskSubmitted, blocking_handler)

    submission = asyncio.create_task(manager.submit_task("sample", sample_operation))

    await entered.wait()

    shutdown = asyncio.create_task(manager.stop())
    await asyncio.sleep(0)

    shutdown.cancel()

    with pytest.raises(asyncio.CancelledError):
        await shutdown

    assert manager.status is TaskManagerStatus.STOPPING

    release.set()
    await submission

    await manager.stop()

    assert manager.status is TaskManagerStatus.STOPPED
    assert manager.active_notifications == 0


# ---------------------------------------------------------
# Background execution and outcomes
# ---------------------------------------------------------


@pytest.mark.asyncio
async def test_background_execution_runs_operation_and_stores_result(
    running_manager,
) -> None:
    manager, _ = running_manager
    task = await manager.submit_task("returns-value", sample_operation)

    completed = await manager.wait_for_task(task.task_id)

    assert completed.status is TaskStatus.COMPLETED
    assert completed.started_at is not None
    assert completed.finished_at is not None
    assert completed.version == 2
    assert await manager.get_task_result(task.task_id) == "completed"


@pytest.mark.asyncio
async def test_background_execution_preserves_none_as_a_valid_result(
    running_manager,
) -> None:
    manager, _ = running_manager

    async def operation() -> None:
        return None

    task = await manager.submit_task("none-result", operation)
    completed = await manager.wait_for_task(task.task_id)

    assert completed.status is TaskStatus.COMPLETED
    assert await manager.get_task_result(task.task_id) is None


@pytest.mark.asyncio
async def test_operation_failure_sets_failed_status_and_preserves_exception(
    running_manager,
) -> None:
    manager, _ = running_manager
    original_error = ValueError("operation failed")

    async def operation() -> None:
        raise original_error

    task = await manager.submit_task("fails", operation)
    failed = await manager.wait_for_task(task.task_id)

    assert failed.status is TaskStatus.FAILED
    assert failed.started_at is not None
    assert failed.finished_at is not None
    assert failed.version == 2
    assert await manager.get_task_error(task.task_id) is original_error


@pytest.mark.asyncio
async def test_task_result_is_unavailable_before_completion(
    running_manager,
) -> None:
    manager, _ = running_manager
    entered = asyncio.Event()
    release = asyncio.Event()

    async def operation() -> str:
        entered.set()
        await release.wait()
        return "done"

    task = await manager.submit_task("blocked", operation)
    await entered.wait()

    try:
        with pytest.raises(TaskResultNotAvailableError):
            await manager.get_task_result(task.task_id)
    finally:
        release.set()

    await manager.wait_for_task(task.task_id)


@pytest.mark.asyncio
async def test_task_error_is_unavailable_for_successful_task(
    running_manager,
) -> None:
    manager, _ = running_manager
    task = await manager.submit_task("successful", sample_operation)
    await manager.wait_for_task(task.task_id)

    with pytest.raises(TaskResultNotAvailableError):
        await manager.get_task_error(task.task_id)


@pytest.mark.asyncio
async def test_task_result_is_unavailable_for_failed_task(
    running_manager,
) -> None:
    manager, _ = running_manager

    async def operation() -> None:
        raise RuntimeError("failed")

    task = await manager.submit_task("failed", operation)
    await manager.wait_for_task(task.task_id)

    with pytest.raises(TaskResultNotAvailableError):
        await manager.get_task_result(task.task_id)


@pytest.mark.asyncio
async def test_task_lifecycle_events_are_published_in_order(
    running_manager,
) -> None:
    manager, event_bus = running_manager
    observed: list[str] = []

    async def on_submitted(event: TaskSubmitted) -> None:
        observed.append("submitted")

    async def on_started(event: TaskStarted) -> None:
        observed.append("started")

    async def on_completed(event: TaskCompleted) -> None:
        observed.append("completed")

    event_bus.subscribe(TaskSubmitted, on_submitted)
    event_bus.subscribe(TaskStarted, on_started)
    event_bus.subscribe(TaskCompleted, on_completed)

    task = await manager.submit_task("event-order", sample_operation)
    await manager.wait_for_task(task.task_id)

    assert observed == ["submitted", "started", "completed"]


@pytest.mark.asyncio
async def test_failed_task_publishes_exception_type_without_message(
    running_manager,
) -> None:
    manager, event_bus = running_manager
    failures: list[TaskFailed] = []

    async def handler(event: TaskFailed) -> None:
        failures.append(event)

    async def operation() -> None:
        raise ValueError("sensitive detail must not be in event")

    event_bus.subscribe(TaskFailed, handler)
    task = await manager.submit_task("failure-event", operation)
    await manager.wait_for_task(task.task_id)

    assert len(failures) == 1
    assert failures[0].error_type == "ValueError"
    assert not hasattr(failures[0], "error_message")


# ---------------------------------------------------------
# Bounded admission and concurrency
# ---------------------------------------------------------


@pytest.mark.asyncio
async def test_manager_uses_default_capacity() -> None:
    manager = TaskManager(EventBus())

    assert manager.max_concurrent_tasks == 2
    assert manager.max_pending_tasks == 50


@pytest.mark.asyncio
async def test_manager_accepts_custom_capacity() -> None:
    manager = TaskManager(
        EventBus(),
        max_concurrent_tasks=4,
        max_pending_tasks=20,
    )

    assert manager.max_concurrent_tasks == 4
    assert manager.max_pending_tasks == 20


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_concurrent_tasks", 0),
        ("max_concurrent_tasks", -1),
        ("max_concurrent_tasks", True),
        ("max_pending_tasks", 0),
        ("max_pending_tasks", -1),
        ("max_pending_tasks", False),
    ],
)
def test_manager_rejects_invalid_capacity(field: str, value: object) -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        TaskManager(EventBus(), **{field: value})


@pytest.mark.asyncio
async def test_pending_capacity_rejects_overflow_without_dropping_accepted_tasks() -> None:
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(
        event_bus,
        max_concurrent_tasks=1,
        max_pending_tasks=1,
    )
    await manager.start()

    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_operation() -> None:
        entered.set()
        await release.wait()

    try:
        running = await manager.submit_task("running", blocked_operation)
        await entered.wait()
        pending = await manager.submit_task("pending", sample_operation)

        with pytest.raises(TaskCapacityError) as error:
            await manager.submit_task("overflow", sample_operation)

        assert error.value.max_pending_tasks == 1
        assert manager.task_count == 2
        assert manager.active_execution_count == 1
        assert manager.pending_task_count == 1

        release.set()
        await manager.wait_for_task(running.task_id)
        await manager.wait_for_task(pending.task_id)

    finally:
        release.set()
        await manager.stop()
        await event_bus.stop()


@pytest.mark.asyncio
async def test_execution_never_exceeds_configured_concurrency() -> None:
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(event_bus, max_concurrent_tasks=2, max_pending_tasks=10)
    await manager.start()

    active = 0
    maximum_active = 0
    two_started = asyncio.Event()
    release = asyncio.Event()

    async def operation() -> None:
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(maximum_active, active)
        if active == 2:
            two_started.set()
        await release.wait()
        active -= 1

    try:
        tasks = [await manager.submit_task(f"concurrent-{index}", operation) for index in range(5)]

        await two_started.wait()
        assert manager.active_execution_count == 2
        assert manager.pending_task_count == 3
        assert maximum_active == 2

        release.set()
        for task in tasks:
            await manager.wait_for_task(task.task_id)

        assert maximum_active == 2
        assert manager.active_execution_count == 0

    finally:
        release.set()
        await manager.stop()
        await event_bus.stop()


@pytest.mark.asyncio
async def test_wait_for_task_returns_terminal_snapshot(
    running_manager,
) -> None:
    manager, _ = running_manager
    task = await manager.submit_task("waitable", sample_operation)

    completed = await manager.wait_for_task(task.task_id)

    assert completed.task_id == task.task_id
    assert completed.status is TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_wait_for_task_rejects_unknown_identifier(
    running_manager,
) -> None:
    manager, _ = running_manager

    with pytest.raises(TaskNotFoundError):
        await manager.wait_for_task(uuid4())


@pytest.mark.asyncio
async def test_notification_failure_does_not_change_successful_task_outcome(
    running_manager,
) -> None:
    manager, event_bus = running_manager

    async def failing_started_handler(event: TaskStarted) -> None:
        raise RuntimeError("started notification failed")

    async def failing_completed_handler(event: TaskCompleted) -> None:
        raise RuntimeError("completed notification failed")

    event_bus.subscribe(TaskStarted, failing_started_handler)
    event_bus.subscribe(TaskCompleted, failing_completed_handler)

    task = await manager.submit_task("notification-independent", sample_operation)
    completed = await manager.wait_for_task(task.task_id)
    errors = await manager.get_task_notification_errors(task.task_id)

    assert completed.status is TaskStatus.COMPLETED
    assert await manager.get_task_result(task.task_id) == "completed"
    assert len(errors) == 2
    assert all(isinstance(error, EventDispatchError) for error in errors)


@pytest.mark.asyncio
async def test_failure_notification_error_does_not_replace_original_exception(
    running_manager,
) -> None:
    manager, event_bus = running_manager
    original_error = LookupError("original operation error")

    async def failing_handler(event: TaskFailed) -> None:
        raise RuntimeError("failure notification error")

    async def operation() -> None:
        raise original_error

    event_bus.subscribe(TaskFailed, failing_handler)
    task = await manager.submit_task("failure-notification", operation)
    failed = await manager.wait_for_task(task.task_id)

    assert failed.status is TaskStatus.FAILED
    assert await manager.get_task_error(task.task_id) is original_error
    notification_errors = await manager.get_task_notification_errors(task.task_id)
    assert len(notification_errors) == 1


@pytest.mark.asyncio
async def test_shutdown_waits_for_running_operations() -> None:
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(event_bus)
    await manager.start()

    entered = asyncio.Event()
    release = asyncio.Event()
    operation_finished = asyncio.Event()

    async def operation() -> str:
        entered.set()
        await release.wait()
        operation_finished.set()
        return "finished"

    task = await manager.submit_task("shutdown-drain", operation)
    await entered.wait()

    shutdown = asyncio.create_task(manager.stop())
    await asyncio.sleep(0)

    assert manager.status is TaskManagerStatus.STOPPING
    assert not shutdown.done()

    release.set()
    await shutdown

    assert operation_finished.is_set()
    assert manager.status is TaskManagerStatus.STOPPED
    assert (await manager.get_task(task.task_id)).status is TaskStatus.COMPLETED
    assert await manager.get_task_result(task.task_id) == "finished"

    await event_bus.stop()


@pytest.mark.asyncio
async def test_task_inspection_remains_available_after_shutdown() -> None:
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(event_bus)
    await manager.start()

    task = await manager.submit_task("retained-history", sample_operation)
    await manager.wait_for_task(task.task_id)
    await manager.stop()

    assert (await manager.get_task(task.task_id)).status is TaskStatus.COMPLETED
    assert await manager.get_task_result(task.task_id) == "completed"

    await event_bus.stop()


# ---------------------------------------------------------
# Individual task cancellation and lifecycle coordination
# ---------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_pending_task_while_waiting_for_execution_slot() -> None:
    """Cancel a queued task without starting its operation."""
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(event_bus, max_concurrent_tasks=1, max_pending_tasks=5)
    await manager.start()

    operation_started = asyncio.Event()
    release_running = asyncio.Event()
    cancelled_events: list[TaskCancelled] = []

    async def running_operation() -> None:
        operation_started.set()
        await release_running.wait()

    async def on_cancelled(event: TaskCancelled) -> None:
        cancelled_events.append(event)

    event_bus.subscribe(TaskCancelled, on_cancelled)

    try:
        running = await manager.submit_task("running", running_operation)
        await operation_started.wait()
        pending = await manager.submit_task("queued", sample_operation)

        assert (await manager.get_task(pending.task_id)).status is TaskStatus.PENDING
        assert await manager.cancel_task(pending.task_id) is True

        cancelled = await manager.wait_for_task(pending.task_id)
        assert cancelled.status is TaskStatus.CANCELLED
        assert cancelled.started_at is None
        assert cancelled.finished_at is not None
        assert cancelled.version == 1
        assert manager.cancelled_task_count == 1
        assert len(cancelled_events) == 1
        assert cancelled_events[0].task == cancelled

        with pytest.raises(TaskResultNotAvailableError):
            await manager.get_task_result(pending.task_id)

        release_running.set()
        completed_running = await manager.wait_for_task(running.task_id)
        assert completed_running.status is TaskStatus.COMPLETED

    finally:
        release_running.set()
        await manager.stop()
        await event_bus.stop()


@pytest.mark.asyncio
async def test_cancel_running_task_runs_operation_cleanup_and_publishes_event(
    running_manager,
) -> None:
    manager, event_bus = running_manager
    entered = asyncio.Event()
    cleaned_up = asyncio.Event()
    never_release = asyncio.Event()
    cancelled_events: list[TaskCancelled] = []

    async def operation() -> str:
        entered.set()
        try:
            await never_release.wait()
            return "unexpected"
        finally:
            cleaned_up.set()

    async def on_cancelled(event: TaskCancelled) -> None:
        cancelled_events.append(event)

    event_bus.subscribe(TaskCancelled, on_cancelled)
    task = await manager.submit_task("running-cancel", operation)
    await entered.wait()

    assert await manager.cancel_task(task.task_id) is True
    cancelled = await manager.wait_for_task(task.task_id)

    assert cleaned_up.is_set()
    assert cancelled.status is TaskStatus.CANCELLED
    assert cancelled.started_at is not None
    assert cancelled.finished_at is not None
    assert cancelled.version == 2
    assert len(cancelled_events) == 1
    assert cancelled_events[0].task == cancelled


@pytest.mark.asyncio
async def test_cancel_task_returns_false_for_completed_task(running_manager) -> None:
    manager, _ = running_manager
    task = await manager.submit_task("already-completed", sample_operation)
    completed = await manager.wait_for_task(task.task_id)

    assert completed.status is TaskStatus.COMPLETED
    assert await manager.cancel_task(task.task_id) is False


@pytest.mark.asyncio
async def test_cancel_task_returns_false_for_repeated_running_request(
    running_manager,
) -> None:
    manager, _ = running_manager
    entered = asyncio.Event()
    never_release = asyncio.Event()

    async def operation() -> None:
        entered.set()
        await never_release.wait()

    task = await manager.submit_task("repeated-cancel", operation)
    await entered.wait()

    assert await manager.cancel_task(task.task_id) is True
    assert await manager.cancel_task(task.task_id) is False

    cancelled = await manager.wait_for_task(task.task_id)
    assert cancelled.status is TaskStatus.CANCELLED


@pytest.mark.asyncio
async def test_cancel_task_rejects_unknown_identifier(running_manager) -> None:
    manager, _ = running_manager

    with pytest.raises(TaskNotFoundError):
        await manager.cancel_task(uuid4())


@pytest.mark.asyncio
async def test_cancel_task_rejects_invalid_identifier(running_manager) -> None:
    manager, _ = running_manager

    with pytest.raises(TypeError):
        await manager.cancel_task("invalid-id")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_cancelled_task_does_not_expose_result_or_error(running_manager) -> None:
    manager, _ = running_manager
    entered = asyncio.Event()
    never_release = asyncio.Event()

    async def operation() -> None:
        entered.set()
        await never_release.wait()

    task = await manager.submit_task("no-cancelled-result", operation)
    await entered.wait()
    await manager.cancel_task(task.task_id)
    cancelled = await manager.wait_for_task(task.task_id)

    assert cancelled.status is TaskStatus.CANCELLED
    with pytest.raises(TaskResultNotAvailableError):
        await manager.get_task_result(task.task_id)
    with pytest.raises(TaskResultNotAvailableError):
        await manager.get_task_error(task.task_id)


@pytest.mark.asyncio
async def test_cancel_notification_failure_does_not_change_cancelled_outcome(
    running_manager,
) -> None:
    manager, event_bus = running_manager
    entered = asyncio.Event()
    never_release = asyncio.Event()

    async def operation() -> None:
        entered.set()
        await never_release.wait()

    async def failing_cancel_handler(event: TaskCancelled) -> None:
        raise RuntimeError("cancel notification failed")

    event_bus.subscribe(TaskCancelled, failing_cancel_handler)
    task = await manager.submit_task("cancel-notification-failure", operation)
    await entered.wait()

    assert await manager.cancel_task(task.task_id) is True
    cancelled = await manager.wait_for_task(task.task_id)
    notification_errors = await manager.get_task_notification_errors(task.task_id)

    assert cancelled.status is TaskStatus.CANCELLED
    assert len(notification_errors) == 1
    assert isinstance(notification_errors[0], EventDispatchError)


@pytest.mark.asyncio
async def test_cancel_task_is_allowed_while_manager_is_stopping() -> None:
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(event_bus)
    await manager.start()

    entered = asyncio.Event()
    never_release = asyncio.Event()

    async def operation() -> None:
        entered.set()
        await never_release.wait()

    task = await manager.submit_task("cancel-during-stop", operation)
    await entered.wait()

    shutdown = asyncio.create_task(manager.stop())
    try:
        await asyncio.sleep(0)
        assert manager.status is TaskManagerStatus.STOPPING
        assert await manager.cancel_task(task.task_id) is True
        await shutdown

        cancelled = await manager.get_task(task.task_id)
        assert cancelled.status is TaskStatus.CANCELLED
        assert manager.status is TaskManagerStatus.STOPPED

    finally:
        never_release.set()
        if not shutdown.done():
            await manager.stop()
        await event_bus.stop()


@pytest.mark.asyncio
async def test_pending_task_can_be_cancelled_during_submission_notification(
    running_manager,
) -> None:
    """Handle a subscriber cancelling the task from TaskSubmitted delivery."""
    manager, event_bus = running_manager
    cancellation_results: list[bool] = []
    cancelled_events: list[TaskCancelled] = []

    async def cancel_during_submission(event: TaskSubmitted) -> None:
        cancellation_results.append(await manager.cancel_task(event.task.task_id))

    async def on_cancelled(event: TaskCancelled) -> None:
        cancelled_events.append(event)

    event_bus.subscribe(TaskSubmitted, cancel_during_submission)
    event_bus.subscribe(TaskCancelled, on_cancelled)

    submitted = await manager.submit_task("cancel-in-submitted-handler", sample_operation)
    terminal = await manager.wait_for_task(submitted.task_id)

    assert cancellation_results == [True]
    assert terminal.status is TaskStatus.CANCELLED
    assert len(cancelled_events) == 1
    assert manager.active_notifications == 0


@pytest.mark.asyncio
async def test_cancel_during_task_started_notification_finalizes_task(
    running_manager,
) -> None:
    manager, event_bus = running_manager
    started_handler_entered = asyncio.Event()
    never_release_handler = asyncio.Event()
    operation_called = asyncio.Event()

    async def blocking_started_handler(event: TaskStarted) -> None:
        started_handler_entered.set()
        await never_release_handler.wait()

    async def operation() -> None:
        operation_called.set()

    event_bus.subscribe(TaskStarted, blocking_started_handler)
    task = await manager.submit_task("cancel-during-start-event", operation)
    await started_handler_entered.wait()

    assert await manager.cancel_task(task.task_id) is True
    cancelled = await manager.wait_for_task(task.task_id)

    assert cancelled.status is TaskStatus.CANCELLED
    assert cancelled.started_at is not None
    assert cancelled.finished_at is not None
    assert not operation_called.is_set()
    assert manager.active_notifications == 0


# ---------------------------------------------------------
# Configurable graceful shutdown policies
# ---------------------------------------------------------


@pytest.mark.asyncio
async def test_shutdown_policy_defaults_to_drain() -> None:
    """The default policy preserves previously accepted work."""
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(event_bus)
    await manager.start()

    started = asyncio.Event()
    release = asyncio.Event()

    async def operation() -> str:
        started.set()
        await release.wait()
        return "drained"

    try:
        task = await manager.submit_task("default-drain", operation)
        await started.wait()

        shutdown = asyncio.create_task(manager.stop())
        await asyncio.sleep(0)

        assert manager.status is TaskManagerStatus.STOPPING
        assert not shutdown.done()

        release.set()
        await asyncio.wait_for(shutdown, timeout=2)

        terminal = await manager.get_task(task.task_id)
        assert terminal.status is TaskStatus.COMPLETED
        assert await manager.get_task_result(task.task_id) == "drained"
    finally:
        release.set()
        if manager.status in (TaskManagerStatus.RUNNING, TaskManagerStatus.STOPPING):
            await manager.stop()
        if event_bus.state is EventBusState.RUNNING:
            await event_bus.stop()


@pytest.mark.asyncio
async def test_shutdown_rejects_invalid_policy_without_changing_state(
    running_manager,
) -> None:
    """Reject raw strings instead of silently coercing shutdown policies."""
    manager, _ = running_manager

    with pytest.raises(InvalidTaskDefinitionError):
        await manager.stop(policy="cancel_all")  # type: ignore[arg-type]

    assert manager.status is TaskManagerStatus.RUNNING


@pytest.mark.asyncio
async def test_shutdown_cancel_pending_leaves_running_tasks_to_finish() -> None:
    """Cancel queued work while allowing already-running work to drain."""
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(
        event_bus,
        max_concurrent_tasks=1,
        max_pending_tasks=4,
    )
    await manager.start()

    running_started = asyncio.Event()
    release_running = asyncio.Event()
    pending_operation_started = asyncio.Event()
    pending_cancelled = asyncio.Event()

    async def running_operation() -> str:
        running_started.set()
        await release_running.wait()
        return "finished normally"

    async def pending_operation() -> None:
        pending_operation_started.set()

    async def on_cancelled(event: TaskCancelled) -> None:
        if event.task.name == "queued":
            pending_cancelled.set()

    event_bus.subscribe(TaskCancelled, on_cancelled)

    try:
        running = await manager.submit_task("running", running_operation)
        await running_started.wait()
        queued = await manager.submit_task("queued", pending_operation)

        shutdown = asyncio.create_task(manager.stop(policy=TaskShutdownPolicy.CANCEL_PENDING))
        await asyncio.wait_for(pending_cancelled.wait(), timeout=2)

        assert manager.status is TaskManagerStatus.STOPPING
        assert (await manager.get_task(running.task_id)).status is TaskStatus.RUNNING
        assert (await manager.get_task(queued.task_id)).status is TaskStatus.CANCELLED
        assert not pending_operation_started.is_set()
        assert not shutdown.done()

        release_running.set()
        await asyncio.wait_for(shutdown, timeout=2)

        assert (await manager.get_task(running.task_id)).status is TaskStatus.COMPLETED
        assert (await manager.get_task(queued.task_id)).status is TaskStatus.CANCELLED
        assert manager.status is TaskManagerStatus.STOPPED
    finally:
        release_running.set()
        if manager.status in (TaskManagerStatus.RUNNING, TaskManagerStatus.STOPPING):
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)
        if event_bus.state is EventBusState.RUNNING:
            await event_bus.stop()


@pytest.mark.asyncio
async def test_shutdown_cancel_all_cancels_running_and_pending_tasks() -> None:
    """Cancel active operations and queued work, then await their cleanup."""
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(
        event_bus,
        max_concurrent_tasks=1,
        max_pending_tasks=4,
    )
    await manager.start()

    running_started = asyncio.Event()
    running_cleanup = asyncio.Event()
    never_release = asyncio.Event()
    pending_operation_started = asyncio.Event()

    async def running_operation() -> None:
        running_started.set()
        try:
            await never_release.wait()
        finally:
            running_cleanup.set()

    async def pending_operation() -> None:
        pending_operation_started.set()

    try:
        running = await manager.submit_task("running", running_operation)
        await running_started.wait()
        pending = await manager.submit_task("pending", pending_operation)

        await asyncio.wait_for(
            manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL),
            timeout=3,
        )

        running_terminal = await manager.get_task(running.task_id)
        pending_terminal = await manager.get_task(pending.task_id)

        assert running_terminal.status is TaskStatus.CANCELLED
        assert pending_terminal.status is TaskStatus.CANCELLED
        assert running_cleanup.is_set()
        assert not pending_operation_started.is_set()
        assert manager.cancelled_task_count == 2
        assert manager.status is TaskManagerStatus.STOPPED
    finally:
        never_release.set()
        if manager.status in (TaskManagerStatus.RUNNING, TaskManagerStatus.STOPPING):
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)
        if event_bus.state is EventBusState.RUNNING:
            await event_bus.stop()


@pytest.mark.asyncio
async def test_shutdown_cancel_all_waits_for_cancel_notifications() -> None:
    """The manager must not stop before cancellation event handlers drain."""
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(event_bus)
    await manager.start()

    operation_started = asyncio.Event()
    never_release = asyncio.Event()
    handler_entered = asyncio.Event()
    release_handler = asyncio.Event()

    async def operation() -> None:
        operation_started.set()
        await never_release.wait()

    async def blocking_cancel_handler(event: TaskCancelled) -> None:
        handler_entered.set()
        await release_handler.wait()

    event_bus.subscribe(TaskCancelled, blocking_cancel_handler)

    try:
        task = await manager.submit_task("cancel-notification-drain", operation)
        await operation_started.wait()

        shutdown = asyncio.create_task(manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL))
        await asyncio.wait_for(handler_entered.wait(), timeout=2)

        assert manager.status is TaskManagerStatus.STOPPING
        assert manager.active_notifications >= 1
        assert not shutdown.done()

        release_handler.set()
        await asyncio.wait_for(shutdown, timeout=2)

        assert (await manager.get_task(task.task_id)).status is TaskStatus.CANCELLED
        assert manager.active_notifications == 0
        assert manager.status is TaskManagerStatus.STOPPED
    finally:
        never_release.set()
        release_handler.set()
        if manager.status in (TaskManagerStatus.RUNNING, TaskManagerStatus.STOPPING):
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)
        if event_bus.state is EventBusState.RUNNING:
            await event_bus.stop()


@pytest.mark.asyncio
async def test_shutdown_cancel_all_records_cancel_notification_failures(
    running_manager,
) -> None:
    """Handler failures do not prevent task cancellation or manager shutdown."""
    manager, event_bus = running_manager

    started = asyncio.Event()
    never_release = asyncio.Event()

    async def operation() -> None:
        started.set()
        await never_release.wait()

    async def failing_handler(event: TaskCancelled) -> None:
        raise RuntimeError("cancel event subscriber failed")

    event_bus.subscribe(TaskCancelled, failing_handler)
    task = await manager.submit_task("cancel-handler-failure", operation)
    await started.wait()

    try:
        await asyncio.wait_for(
            manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL),
            timeout=2,
        )

        terminal = await manager.get_task(task.task_id)
        errors = await manager.get_task_notification_errors(task.task_id)

        assert terminal.status is TaskStatus.CANCELLED
        assert len(errors) == 1
        assert isinstance(errors[0], EventDispatchError)
        assert manager.status is TaskManagerStatus.STOPPED
    finally:
        never_release.set()


@pytest.mark.asyncio
async def test_cancel_pending_shutdown_policy_is_atomic_with_worker_start() -> None:
    """A task pending when the policy is applied cannot race into execution."""
    event_bus = EventBus()
    await event_bus.start()
    manager = TaskManager(event_bus, max_concurrent_tasks=1, max_pending_tasks=3)
    await manager.start()

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    second_started = asyncio.Event()
    pending_cancelled = asyncio.Event()

    async def first_operation() -> None:
        first_started.set()
        await release_first.wait()

    async def second_operation() -> None:
        second_started.set()

    async def on_cancelled(event: TaskCancelled) -> None:
        if event.task.name == "second":
            pending_cancelled.set()

    event_bus.subscribe(TaskCancelled, on_cancelled)

    try:
        await manager.submit_task("first", first_operation)
        await first_started.wait()
        second = await manager.submit_task("second", second_operation)

        shutdown = asyncio.create_task(manager.stop(policy=TaskShutdownPolicy.CANCEL_PENDING))
        await asyncio.wait_for(pending_cancelled.wait(), timeout=2)
        release_first.set()
        await asyncio.wait_for(shutdown, timeout=2)

        assert (await manager.get_task(second.task_id)).status is TaskStatus.CANCELLED
        assert not second_started.is_set()
    finally:
        release_first.set()
        if manager.status in (TaskManagerStatus.RUNNING, TaskManagerStatus.STOPPING):
            await manager.stop(policy=TaskShutdownPolicy.CANCEL_ALL)
        if event_bus.state is EventBusState.RUNNING:
            await event_bus.stop()
