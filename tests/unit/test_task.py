"""Unit tests for AURA AI task contracts."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from aura.core.events import Event
from aura.core.exceptions import InvalidTaskDefinitionError
from aura.core.task import (
    Task,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
    TaskStarted,
    TaskStatus,
    TaskSubmitted,
)

CREATED = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
STARTED = CREATED + timedelta(seconds=1)
FINISHED = STARTED + timedelta(seconds=2)


def create_task(**overrides: object) -> Task:
    """Create a valid pending task with optional field overrides."""
    data: dict[str, object] = {
        "task_id": uuid4(),
        "name": "test-task",
        "status": TaskStatus.PENDING,
        "created_at": CREATED,
    }
    data.update(overrides)
    return Task(**data)  # type: ignore[arg-type]


# ---------------------------------------------------------
# Valid task lifecycle snapshots
# ---------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "started_at", "finished_at"),
    [
        (TaskStatus.PENDING, None, None),
        (TaskStatus.RUNNING, STARTED, None),
        (TaskStatus.COMPLETED, STARTED, FINISHED),
        (TaskStatus.FAILED, STARTED, FINISHED),
        (TaskStatus.CANCELLED, None, FINISHED),
        (TaskStatus.CANCELLED, STARTED, FINISHED),
    ],
)
def test_task_accepts_valid_lifecycle_snapshots(
    status: TaskStatus,
    started_at: datetime | None,
    finished_at: datetime | None,
) -> None:
    """Accept all valid task lifecycle timestamp combinations."""
    task = create_task(
        status=status,
        started_at=started_at,
        finished_at=finished_at,
    )

    assert task.status is status
    assert task.started_at == started_at
    assert task.finished_at == finished_at


# ---------------------------------------------------------
# Identity and field validation
# ---------------------------------------------------------


def test_task_rejects_invalid_task_id() -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(task_id="invalid-id")


def test_task_rejects_invalid_session_id() -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(session_id="invalid-session-id")


@pytest.mark.parametrize("name", ["", "   ", None, 123])
def test_task_rejects_invalid_name(name: object) -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(name=name)


def test_task_rejects_invalid_status() -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(status="pending")


# ---------------------------------------------------------
# Version validation
# ---------------------------------------------------------


@pytest.mark.parametrize("version", [-1, True, False, 1.5, "1"])
def test_task_rejects_invalid_version(version: object) -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(version=version)


def test_task_accepts_zero_version() -> None:
    task = create_task(version=0)

    assert task.version == 0


# ---------------------------------------------------------
# Timestamp validation
# ---------------------------------------------------------


def test_task_rejects_naive_created_at() -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(created_at=datetime(2026, 12, 2, 12, 0))


def test_task_rejects_naive_started_at() -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(
            status=TaskStatus.RUNNING,
            started_at=datetime(2026, 12, 2, 12, 1),
        )


def test_task_rejects_naive_finished_at() -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(
            status=TaskStatus.COMPLETED,
            started_at=STARTED,
            finished_at=datetime(2026, 12, 2, 12, 2),
        )


# ---------------------------------------------------------
# Lifecycle invariant validation
# ---------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "started_at", "finished_at"),
    [
        (TaskStatus.PENDING, STARTED, None),
        (TaskStatus.PENDING, None, FINISHED),
        (TaskStatus.RUNNING, None, None),
        (TaskStatus.RUNNING, STARTED, FINISHED),
        (TaskStatus.COMPLETED, None, FINISHED),
        (TaskStatus.COMPLETED, STARTED, None),
        (TaskStatus.FAILED, None, FINISHED),
        (TaskStatus.FAILED, STARTED, None),
        (TaskStatus.CANCELLED, None, None),
    ],
)
def test_task_rejects_invalid_lifecycle_timestamps(
    status: TaskStatus,
    started_at: datetime | None,
    finished_at: datetime | None,
) -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(
            status=status,
            started_at=started_at,
            finished_at=finished_at,
        )


# ---------------------------------------------------------
# Chronological ordering
# ---------------------------------------------------------


def test_task_rejects_started_at_before_created_at() -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(
            status=TaskStatus.RUNNING,
            started_at=CREATED - timedelta(seconds=1),
        )


def test_task_rejects_finished_at_before_started_at() -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(
            status=TaskStatus.COMPLETED,
            started_at=STARTED,
            finished_at=CREATED,
        )


def test_task_rejects_cancelled_task_finished_before_creation() -> None:
    with pytest.raises(InvalidTaskDefinitionError):
        create_task(
            status=TaskStatus.CANCELLED,
            finished_at=CREATED - timedelta(seconds=1),
        )


# ---------------------------------------------------------
# Immutability
# ---------------------------------------------------------


def test_task_is_immutable() -> None:
    task = create_task()

    with pytest.raises(FrozenInstanceError):
        task.status = TaskStatus.RUNNING  # type: ignore[misc]


# ---------------------------------------------------------
# Task lifecycle event contracts
# ---------------------------------------------------------


@pytest.mark.parametrize(
    ("event_type", "status", "started_at", "finished_at"),
    [
        (TaskSubmitted, TaskStatus.PENDING, None, None),
        (TaskStarted, TaskStatus.RUNNING, STARTED, None),
        (TaskCompleted, TaskStatus.COMPLETED, STARTED, FINISHED),
        (TaskFailed, TaskStatus.FAILED, STARTED, FINISHED),
        (TaskCancelled, TaskStatus.CANCELLED, None, FINISHED),
    ],
)
def test_task_lifecycle_event_accepts_matching_task(
    event_type: type[Event],
    status: TaskStatus,
    started_at: datetime | None,
    finished_at: datetime | None,
) -> None:
    """Accept a task snapshot matching the lifecycle event."""
    task = create_task(
        status=status,
        started_at=started_at,
        finished_at=finished_at,
    )

    if event_type is TaskFailed:
        event = TaskFailed(task=task, error_type="ValueError")
    else:
        event = event_type(task=task)

    assert isinstance(event, Event)
    assert event.task is task
    assert event.task.status is status


@pytest.mark.parametrize(
    ("event_type", "wrong_status", "started_at", "finished_at"),
    [
        (TaskSubmitted, TaskStatus.RUNNING, STARTED, None),
        (TaskStarted, TaskStatus.PENDING, None, None),
        (TaskCompleted, TaskStatus.FAILED, STARTED, FINISHED),
        (TaskFailed, TaskStatus.COMPLETED, STARTED, FINISHED),
        (TaskCancelled, TaskStatus.PENDING, None, None),
    ],
)
def test_task_lifecycle_event_rejects_mismatched_status(
    event_type: type[Event],
    wrong_status: TaskStatus,
    started_at: datetime | None,
    finished_at: datetime | None,
) -> None:
    """Reject a task snapshot with an incorrect lifecycle status."""
    task = create_task(
        status=wrong_status,
        started_at=started_at,
        finished_at=finished_at,
    )

    with pytest.raises(InvalidTaskDefinitionError):
        if event_type is TaskFailed:
            TaskFailed(task=task, error_type="ValueError")
        else:
            event_type(task=task)


def test_task_event_rejects_non_task_snapshot() -> None:
    """Reject objects that are not Task snapshots."""
    with pytest.raises(InvalidTaskDefinitionError):
        TaskSubmitted(task=object())  # type: ignore[arg-type]


@pytest.mark.parametrize("error_type", ["", "   ", None, 123])
def test_task_failed_rejects_invalid_error_type(error_type: object) -> None:
    """Require a non-empty string identifying the exception type."""
    task = create_task(
        status=TaskStatus.FAILED,
        started_at=STARTED,
        finished_at=FINISHED,
    )

    with pytest.raises(InvalidTaskDefinitionError):
        TaskFailed(
            task=task,
            error_type=error_type,  # type: ignore[arg-type]
        )


def test_task_failed_accepts_valid_error_type() -> None:
    """Accept a valid exception type name."""
    task = create_task(
        status=TaskStatus.FAILED,
        started_at=STARTED,
        finished_at=FINISHED,
    )

    event = TaskFailed(task=task, error_type="ValueError")

    assert event.error_type == "ValueError"
    assert event.task is task


def test_task_event_is_immutable() -> None:
    """Prevent modification of a created lifecycle event."""
    event = TaskSubmitted(task=create_task())

    with pytest.raises(FrozenInstanceError):
        event.task = create_task()  # type: ignore[misc]


def test_task_event_rejects_naive_event_timestamp() -> None:
    """Require timezone-aware event timestamps."""
    with pytest.raises(ValueError, match="timezone-aware"):
        TaskSubmitted(
            task=create_task(),
            occurred_at=datetime(2026, 12, 2, 12, 0),
        )
