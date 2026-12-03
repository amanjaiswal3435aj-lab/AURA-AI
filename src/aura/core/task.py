"""Task data models and lifecycle event contracts for AURA AI."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import ClassVar
from uuid import UUID

from aura.core.events import Event
from aura.core.exceptions import InvalidTaskDefinitionError


class TaskStatus(StrEnum):
    """Supported task lifecycle states."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class Task:
    """Immutable snapshot of a managed application task."""

    task_id: UUID
    name: str
    status: TaskStatus
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    session_id: UUID | None = None
    version: int = 0

    def __post_init__(self) -> None:
        """Validate task identity, version, and timestamp invariants."""

        # 1. Validate task identity.
        if not isinstance(self.task_id, UUID):
            raise InvalidTaskDefinitionError("Task identifier must be a UUID.")

        # 2. Validate task name.
        if not isinstance(self.name, str) or not self.name.strip():
            raise InvalidTaskDefinitionError("Task name must be a non-empty string.")

        # 3. Validate task status.
        if not isinstance(self.status, TaskStatus):
            raise InvalidTaskDefinitionError("Task status must be a TaskStatus value.")

        # 4. Validate optional session identifier.
        if self.session_id is not None and not isinstance(self.session_id, UUID):
            raise InvalidTaskDefinitionError("Session identifier must be a UUID or None.")

        # 5. Validate task version.
        if type(self.version) is not int or self.version < 0:
            raise InvalidTaskDefinitionError("Task version must be a non-negative integer.")

        # 6. Validate timestamps.
        self._validate_timestamp(self.created_at, "created_at")

        if self.started_at is not None:
            self._validate_timestamp(self.started_at, "started_at")

        if self.finished_at is not None:
            self._validate_timestamp(self.finished_at, "finished_at")

        # 7. Validate lifecycle timestamp requirements.
        if self.status is TaskStatus.PENDING:
            if self.started_at is not None or self.finished_at is not None:
                raise InvalidTaskDefinitionError(
                    "A pending task cannot have started_at or finished_at."
                )

        elif self.status is TaskStatus.RUNNING:
            if self.started_at is None or self.finished_at is not None:
                raise InvalidTaskDefinitionError(
                    "A running task requires started_at and must not have finished_at."
                )

        elif self.status in (TaskStatus.COMPLETED, TaskStatus.FAILED):
            if self.started_at is None or self.finished_at is None:
                raise InvalidTaskDefinitionError(
                    "A completed or failed task requires both started_at and finished_at."
                )

        elif self.status is TaskStatus.CANCELLED:
            if self.finished_at is None:
                raise InvalidTaskDefinitionError("A cancelled task requires finished_at.")

        # 8. Validate chronological ordering.
        if self.started_at is not None and self.started_at < self.created_at:
            raise InvalidTaskDefinitionError("Task started_at cannot precede created_at.")

        previous_timestamp = self.started_at or self.created_at

        if self.finished_at is not None and self.finished_at < previous_timestamp:
            raise InvalidTaskDefinitionError(
                "Task finished_at cannot precede its previous lifecycle timestamp."
            )

    @staticmethod
    def _validate_timestamp(value: object, field_name: str) -> None:
        """Require a valid timezone-aware datetime."""

        if not isinstance(value, datetime):
            raise InvalidTaskDefinitionError(f"Task '{field_name}' must be a datetime.")

        if value.tzinfo is None or value.utcoffset() is None:
            raise InvalidTaskDefinitionError(f"Task '{field_name}' must be timezone-aware.")


def _validate_task_event(
    task: Task,
    expected_status: TaskStatus,
    event_name: str,
) -> None:
    """Validate the task snapshot carried by a lifecycle event."""

    if not isinstance(task, Task):
        raise InvalidTaskDefinitionError(f"{event_name} requires a valid Task snapshot.")

    if task.status is not expected_status:
        raise InvalidTaskDefinitionError(
            f"{event_name} requires task status "
            f"'{expected_status.value}', but received '{task.status.value}'."
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class _TaskLifecycleEvent(Event):
    """Base contract for task lifecycle notifications."""

    task: Task
    expected_status: ClassVar[TaskStatus]

    def __post_init__(self) -> None:
        """Validate event metadata and task lifecycle status."""

        Event.__post_init__(self)

        _validate_task_event(
            self.task,
            self.expected_status,
            type(self).__name__,
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskSubmitted(_TaskLifecycleEvent):
    """Published when a task is successfully submitted."""

    expected_status: ClassVar[TaskStatus] = TaskStatus.PENDING


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskStarted(_TaskLifecycleEvent):
    """Published when task execution begins."""

    expected_status: ClassVar[TaskStatus] = TaskStatus.RUNNING


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskCompleted(_TaskLifecycleEvent):
    """Published when a task completes successfully."""

    expected_status: ClassVar[TaskStatus] = TaskStatus.COMPLETED


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskFailed(_TaskLifecycleEvent):
    """Published when task execution fails."""

    expected_status: ClassVar[TaskStatus] = TaskStatus.FAILED

    error_type: str

    def __post_init__(self) -> None:
        """Validate the failure event."""

        _TaskLifecycleEvent.__post_init__(self)

        if not isinstance(self.error_type, str) or not self.error_type.strip():
            raise InvalidTaskDefinitionError("Task failure error_type must be a non-empty string.")


@dataclass(frozen=True, slots=True, kw_only=True)
class TaskCancelled(_TaskLifecycleEvent):
    """Published when a task is cancelled."""

    expected_status: ClassVar[TaskStatus] = TaskStatus.CANCELLED
