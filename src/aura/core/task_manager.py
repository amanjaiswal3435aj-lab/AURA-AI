"""Task lifecycle, bounded admission, and background execution for AURA AI."""

import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from aura.core.event_bus import EventBus, EventBusState, Subscription
from aura.core.exceptions import (
    InvalidTaskDefinitionError,
    SessionNotFoundError,
    TaskCapacityError,
    TaskManagerStateError,
    TaskNotFoundError,
    TaskResultNotAvailableError,
)
from aura.core.session import SessionClosed
from aura.core.session_manager import SessionManager, SessionManagerStatus
from aura.core.task import (
    Task,
    TaskCancelled,
    TaskCompleted,
    TaskFailed,
    TaskStarted,
    TaskStatus,
    TaskSubmitted,
)

TaskOperation = Callable[[], Awaitable[object]]


class TaskManagerStatus(StrEnum):
    """Supported Task Manager lifecycle states."""

    CREATED = "created"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"


class TaskShutdownPolicy(StrEnum):
    """Controls how accepted tasks are handled during manager shutdown."""

    DRAIN = "drain"
    CANCEL_PENDING = "cancel_pending"
    CANCEL_ALL = "cancel_all"


@dataclass(slots=True)
class _TaskRecord:
    """Internal task record containing operation and execution outcome."""

    task: Task
    operation: TaskOperation | None
    worker: asyncio.Task[None] | None = None
    result: object = None
    error: Exception | None = None
    notification_errors: list[Exception] = field(default_factory=list)
    cancellation_requested: bool = False


class TaskManager:
    """Register, execute, and track application-defined asynchronous tasks.

    The manager bounds both active execution and the number of tasks waiting
    for an execution slot. Lifecycle state is authoritative even when an
    event subscriber fails; notification failures are retained separately.

    Shutdown supports draining accepted tasks, cancelling only pending tasks,
    or cancelling all active tasks. Lifecycle notifications are tracked
    independently from operation outcomes.
    """

    name = "task_manager"

    def __init__(
        self,
        event_bus: EventBus,
        session_manager: SessionManager | None = None,
        *,
        max_concurrent_tasks: int = 2,
        max_pending_tasks: int = 50,
        shutdown_timeout_seconds: float = 10.0,
    ) -> None:
        """Initialize the manager with bounded execution capacity."""
        self._validate_limit(max_concurrent_tasks, "max_concurrent_tasks")
        self._validate_limit(max_pending_tasks, "max_pending_tasks")
        if (
            isinstance(shutdown_timeout_seconds, bool)
            or not isinstance(shutdown_timeout_seconds, (int, float))
            or not math.isfinite(shutdown_timeout_seconds)
            or shutdown_timeout_seconds <= 0
        ):
            raise InvalidTaskDefinitionError(
                "shutdown_timeout_seconds must be a finite positive number."
            )
        self._shutdown_timeout_seconds = float(shutdown_timeout_seconds)

        self._event_bus = event_bus
        self._session_manager = session_manager
        self._session_closed_subscription: Subscription | None = None
        self._closed_session_ids: set[UUID] = set()
        self._max_concurrent_tasks = max_concurrent_tasks
        self._max_pending_tasks = max_pending_tasks
        self._semaphore = asyncio.Semaphore(max_concurrent_tasks)

        self._status = TaskManagerStatus.CREATED
        self._records: dict[UUID, _TaskRecord] = {}
        self._workers: set[asyncio.Task[None]] = set()

        self._lock = asyncio.Lock()
        self._shutdown_lock = asyncio.Lock()
        self._shutdown_task: asyncio.Task[None] | None = None
        self._shutdown_policy: TaskShutdownPolicy | None = None

        self._drained = asyncio.Event()
        self._drained.set()
        self._active_notifications = 0

        self._notification_context: ContextVar[bool] = ContextVar(
            f"task_manager_notification_{id(self)}",
            default=False,
        )
        self._execution_context: ContextVar[bool] = ContextVar(
            f"task_manager_execution_{id(self)}",
            default=False,
        )

    @property
    def status(self) -> TaskManagerStatus:
        """Return the current Task Manager lifecycle state."""
        return self._status

    @property
    def max_concurrent_tasks(self) -> int:
        """Return the maximum number of simultaneously executing tasks."""
        return self._max_concurrent_tasks

    @property
    def max_pending_tasks(self) -> int:
        """Return the maximum number of tasks waiting for execution."""
        return self._max_pending_tasks

    @property
    def task_count(self) -> int:
        """Return the total number of task records retained by this manager."""
        return len(self._records)

    @property
    def pending_task_count(self) -> int:
        """Return the number of accepted tasks waiting for an execution slot."""
        return sum(record.task.status is TaskStatus.PENDING for record in self._records.values())

    @property
    def active_execution_count(self) -> int:
        """Return the number of tasks whose operations are currently executing."""
        return sum(record.task.status is TaskStatus.RUNNING for record in self._records.values())

    @property
    def cancelled_task_count(self) -> int:
        """Return the number of tasks that reached the CANCELLED state."""
        return sum(record.task.status is TaskStatus.CANCELLED for record in self._records.values())

    @property
    def active_notifications(self) -> int:
        """Return the number of lifecycle event publications in progress."""
        return self._active_notifications

    async def start(self) -> None:
        """Activate task registration and subscribe to session closure events."""
        async with self._lock:
            if self._status is not TaskManagerStatus.CREATED:
                raise TaskManagerStateError(
                    f"Cannot start Task Manager in '{self._status.value}' state."
                )

            if self._event_bus.state is not EventBusState.RUNNING:
                raise TaskManagerStateError("Event Bus must be running before Task Manager starts.")

            if self._session_manager is not None:
                if self._session_manager.status is not SessionManagerStatus.RUNNING:
                    raise TaskManagerStateError(
                        "Session Manager must be running before Task Manager starts."
                    )

                self._session_closed_subscription = self._event_bus.subscribe(
                    SessionClosed,
                    self._handle_session_closed,
                )

            self._status = TaskManagerStatus.RUNNING

    async def stop(
        self,
        *,
        policy: TaskShutdownPolicy = TaskShutdownPolicy.DRAIN,
    ) -> None:
        """Request bounded, retryable shutdown using a persistent operation."""
        if not isinstance(policy, TaskShutdownPolicy):
            raise InvalidTaskDefinitionError("Shutdown policy must be a TaskShutdownPolicy value.")

        if self._notification_context.get():
            raise TaskManagerStateError(
                "Cannot stop Task Manager from within its own task notification."
            )

        if self._execution_context.get():
            raise TaskManagerStateError(
                "Cannot stop Task Manager from within one of its task operations."
            )

        async with self._shutdown_lock:
            if self._status is TaskManagerStatus.STOPPED:
                return

            if self._shutdown_task is None:
                if self._status is TaskManagerStatus.CREATED:
                    self._status = TaskManagerStatus.STOPPED
                    return

                if self._status is not TaskManagerStatus.RUNNING:
                    raise TaskManagerStateError(
                        f"Cannot initiate shutdown in '{self._status.value}' state."
                    )

                self._status = TaskManagerStatus.STOPPING
                self._shutdown_policy = policy
                self._shutdown_task = asyncio.create_task(
                    self._run_shutdown(policy),
                    name="aura-task-manager-shutdown",
                )

            elif policy is not self._shutdown_policy:
                raise TaskManagerStateError(
                    "A shutdown operation is already active with a different policy."
                )

            elif self._shutdown_task.done():
                shutdown_failed = (
                    self._shutdown_task.cancelled() or self._shutdown_task.exception() is not None
                )

                if shutdown_failed:
                    self._shutdown_task = asyncio.create_task(
                        self._run_shutdown(policy),
                        name="aura-task-manager-shutdown-recovery",
                    )

            shutdown_task = self._shutdown_task

        done, _ = await asyncio.wait(
            {shutdown_task},
            timeout=self._shutdown_timeout_seconds,
        )

        if not done:
            raise TaskManagerStateError(
                "Task Manager shutdown exceeded its configured timeout "
                f"of {self._shutdown_timeout_seconds:.3f} seconds. "
                "Shutdown continues in the background; call stop() again "
                "with the same policy to await completion."
            )

        # Propagate any genuine shutdown failure.
        await asyncio.shield(shutdown_task)

    async def _run_shutdown(self, policy: TaskShutdownPolicy) -> None:
        """Perform shutdown once; this task survives caller timeouts."""
        subscription = self._session_closed_subscription
        if subscription is not None:
            self._event_bus.unsubscribe(subscription.subscription_id)
            self._session_closed_subscription = None

        # Wait for accepted submissions to finish publishing and registering
        # their workers before applying the selected shutdown policy.
        await self._drained.wait()

        if policy is TaskShutdownPolicy.CANCEL_PENDING:
            await self._cancel_pending_tasks_for_shutdown()
        elif policy is TaskShutdownPolicy.CANCEL_ALL:
            await self._cancel_all_tasks_for_shutdown()

        while True:
            await self._drained.wait()

            async with self._lock:
                workers = tuple(self._workers)

            if workers:
                await asyncio.gather(*workers, return_exceptions=True)

            async with self._lock:
                if self._active_notifications == 0 and all(
                    worker.done() for worker in self._workers
                ):
                    self._workers.clear()
                    self._status = TaskManagerStatus.STOPPED
                    return

    async def _cancel_pending_tasks_for_shutdown(self) -> None:
        """Atomically cancel tasks still pending when shutdown policy is applied."""
        pending_events: list[tuple[UUID, TaskCancelled]] = []

        async with self._lock:
            for task_id, record in self._records.items():
                if record.task.status is not TaskStatus.PENDING:
                    continue

                cancelled_task = replace(
                    record.task,
                    status=TaskStatus.CANCELLED,
                    finished_at=datetime.now(UTC),
                    version=record.task.version + 1,
                )
                record.task = cancelled_task
                record.operation = None

                if record.worker is not None:
                    record.worker.cancel()

                self._begin_notification()
                pending_events.append((task_id, TaskCancelled(task=cancelled_task)))

        cancellation: asyncio.CancelledError | None = None
        for task_id, event in pending_events:
            try:
                await self._publish_lifecycle_event(
                    task_id,
                    event,
                    notification_reserved=True,
                )
            except asyncio.CancelledError as error:
                # Continue attempting all already-committed cancellation
                # notifications, then propagate cancellation to the caller.
                if cancellation is None:
                    cancellation = error

        if cancellation is not None:
            raise cancellation

    async def _cancel_all_tasks_for_shutdown(self) -> None:
        """Request cancellation for every task that is not already terminal."""
        async with self._lock:
            task_ids = tuple(
                task_id
                for task_id, record in self._records.items()
                if record.task.status in (TaskStatus.PENDING, TaskStatus.RUNNING)
            )

        cancellation: asyncio.CancelledError | None = None
        for task_id in task_ids:
            try:
                await self.cancel_task(task_id)
            except asyncio.CancelledError as error:
                if cancellation is None:
                    cancellation = error

        if cancellation is not None:
            raise cancellation

    async def submit_task(
        self,
        name: str,
        operation: TaskOperation,
        *,
        session_id: UUID | None = None,
    ) -> Task:
        """Accept a task, publish TaskSubmitted, and schedule its operation.

        Registration is committed before notification. A submission handler
        failure is reported to the caller but does not silently remove the
        accepted task or prevent its operation from being scheduled.
        """
        self._validate_operation(operation)

        if session_id is not None and not isinstance(session_id, UUID):
            raise InvalidTaskDefinitionError("Session identifier must be a UUID or None.")

        if session_id is not None and self._session_manager is not None:
            await self._session_manager.get_session(session_id)

        async with self._lock:
            self._require_running()

            if session_id is not None and session_id in self._closed_session_ids:
                raise SessionNotFoundError(session_id)

            if self.pending_task_count >= self._max_pending_tasks:
                raise TaskCapacityError(self._max_pending_tasks)

            task_id = uuid4()
            while task_id in self._records:
                task_id = uuid4()

            task = Task(
                task_id=task_id,
                name=name,
                status=TaskStatus.PENDING,
                created_at=datetime.now(UTC),
                session_id=session_id,
            )

            self._records[task_id] = _TaskRecord(
                task=task,
                operation=operation,
            )
            self._begin_notification()

        publication_error: BaseException | None = None
        token = self._notification_context.set(True)

        try:
            await self._event_bus.publish(TaskSubmitted(task=task))
        except BaseException as error:
            publication_error = error
        finally:
            self._notification_context.reset(token)
            await self._finish_submission(task_id, publication_error)

        if publication_error is not None:
            raise publication_error

        return task

    async def get_task(self, task_id: UUID) -> Task:
        """Return a registered task snapshot by identifier."""
        self._validate_task_id(task_id)

        async with self._lock:
            self._require_readable()
            record = self._records.get(task_id)

            if record is None:
                raise TaskNotFoundError(task_id)

            return record.task

    async def list_tasks(
        self,
        status: TaskStatus | None = None,
    ) -> tuple[Task, ...]:
        """Return task snapshots, optionally filtered by lifecycle status."""
        if status is not None and not isinstance(status, TaskStatus):
            raise InvalidTaskDefinitionError(
                "Task status filter must be a TaskStatus value or None."
            )

        async with self._lock:
            self._require_readable()
            return tuple(
                record.task
                for record in self._records.values()
                if status is None or record.task.status is status
            )

    async def cancel_task(self, task_id: UUID) -> bool:
        """Request cancellation of one pending or running task.

        Return True when cancellation is accepted. Return False when the task
        is already terminal or a cancellation request is already outstanding.
        A pending task is transitioned immediately; a running task is cancelled
        through its worker so its operation can execute cleanup code.
        """
        self._validate_task_id(task_id)

        pending_event: TaskCancelled | None = None

        async with self._lock:
            if self._status not in (TaskManagerStatus.RUNNING, TaskManagerStatus.STOPPING):
                raise TaskManagerStateError(
                    f"Task cancellation is unavailable in '{self._status.value}' state."
                )

            record = self._records.get(task_id)
            if record is None:
                raise TaskNotFoundError(task_id)

            if record.task.status in (
                TaskStatus.COMPLETED,
                TaskStatus.FAILED,
                TaskStatus.CANCELLED,
            ):
                return False

            worker = record.worker

            if record.task.status is TaskStatus.PENDING:
                # Commit the pending cancellation while holding the same lock
                # used by _run_task before it can transition to RUNNING.
                cancelled_task = replace(
                    record.task,
                    status=TaskStatus.CANCELLED,
                    finished_at=datetime.now(UTC),
                    version=record.task.version + 1,
                )
                record.task = cancelled_task
                record.operation = None

                if worker is not None:
                    worker.cancel()

                # Reserve notification tracking before releasing the lock so
                # shutdown cannot pass its drain barrier before this event.
                self._begin_notification()
                pending_event = TaskCancelled(task=cancelled_task)

            elif record.task.status is TaskStatus.RUNNING:
                if record.cancellation_requested:
                    return False

                if worker is None:
                    raise TaskManagerStateError(
                        f"Running task '{task_id}' has no registered worker."
                    )

                record.cancellation_requested = True
                worker.cancel()
                return True

            else:
                raise TaskManagerStateError(
                    f"Cannot cancel task in '{record.task.status.value}' state."
                )

        if pending_event is not None:
            await self._publish_lifecycle_event(
                task_id,
                pending_event,
                notification_reserved=True,
            )

        return True

    async def wait_for_task(self, task_id: UUID) -> Task:
        """Wait for a task operation to reach a terminal state and return its snapshot."""
        self._validate_task_id(task_id)

        async with self._lock:
            self._require_readable()
            record = self._records.get(task_id)

            if record is None:
                raise TaskNotFoundError(task_id)

            worker = record.worker

        if worker is not None:
            if worker is asyncio.current_task():
                raise TaskManagerStateError("A task operation cannot wait for itself.")
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                # A cancelled worker is a terminal task outcome, not cancellation
                # of the caller waiting to inspect that outcome.
                if not worker.cancelled():
                    raise

        return await self.get_task(task_id)

    async def get_task_result(self, task_id: UUID) -> object:
        """Return a completed task result or raise when no result is available."""
        self._validate_task_id(task_id)

        async with self._lock:
            self._require_readable()
            record = self._records.get(task_id)

            if record is None:
                raise TaskNotFoundError(task_id)

            if record.task.status is not TaskStatus.COMPLETED:
                raise TaskResultNotAvailableError(task_id, record.task.status)

            return record.result

    async def get_task_error(self, task_id: UUID) -> Exception:
        """Return the original operation exception for a failed task."""
        self._validate_task_id(task_id)

        async with self._lock:
            self._require_readable()
            record = self._records.get(task_id)

            if record is None:
                raise TaskNotFoundError(task_id)

            if record.task.status is not TaskStatus.FAILED or record.error is None:
                raise TaskResultNotAvailableError(task_id, record.task.status)

            return record.error

    async def get_task_notification_errors(self, task_id: UUID) -> tuple[Exception, ...]:
        """Return event-handler failures without changing the task outcome."""
        self._validate_task_id(task_id)

        async with self._lock:
            self._require_readable()
            record = self._records.get(task_id)

            if record is None:
                raise TaskNotFoundError(task_id)

            return tuple(record.notification_errors)

    async def _finish_submission(
        self,
        task_id: UUID,
        publication_error: BaseException | None,
    ) -> None:
        """Schedule an accepted operation and finish submission notification tracking."""
        async with self._lock:
            record = self._records[task_id]

            if isinstance(publication_error, Exception):
                record.notification_errors.append(publication_error)

            worker = asyncio.create_task(
                self._run_task(task_id),
                name=f"aura-task-{task_id}",
            )
            record.worker = worker
            self._workers.add(worker)
            worker.add_done_callback(self._workers.discard)

            self._active_notifications -= 1
            if self._active_notifications == 0:
                self._drained.set()

    async def _run_task(self, task_id: UUID) -> None:
        """Run one accepted operation subject to bounded concurrency."""
        token = self._execution_context.set(True)

        try:
            try:
                async with self._semaphore:
                    async with self._lock:
                        record = self._records[task_id]

                        if record.task.status is not TaskStatus.PENDING:
                            return

                        operation = record.operation
                        if operation is None:
                            raise TaskManagerStateError(
                                f"Task '{task_id}' has no available operation."
                            )

                        record.operation = None
                        started_at = datetime.now(UTC)
                        running_task = replace(
                            record.task,
                            status=TaskStatus.RUNNING,
                            started_at=started_at,
                            version=record.task.version + 1,
                        )
                        record.task = running_task

                    await self._publish_lifecycle_event(
                        task_id,
                        TaskStarted(task=running_task),
                    )
                    result = await operation()
                    await self._finish_task(
                        task_id,
                        TaskStatus.COMPLETED,
                        result=result,
                    )

            except asyncio.CancelledError:
                # Pending cancellations are committed by cancel_task() before
                # cancelling the queued worker. _finish_task() is a no-op for
                # that already-terminal snapshot and finalizes running tasks.
                await self._finish_task(task_id, TaskStatus.CANCELLED)
                raise

            except Exception as error:
                await self._finish_task(
                    task_id,
                    TaskStatus.FAILED,
                    error=error,
                )

        finally:
            self._execution_context.reset(token)

    async def _finish_task(
        self,
        task_id: UUID,
        status: TaskStatus,
        *,
        result: object = None,
        error: Exception | None = None,
    ) -> None:
        """Commit a terminal state before publishing its lifecycle event."""
        if status not in (
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        ):
            raise TaskManagerStateError("A task completion transition must be terminal.")

        async with self._lock:
            record = self._records[task_id]

            if record.task.status is not TaskStatus.RUNNING:
                return

            finished_task = replace(
                record.task,
                status=status,
                finished_at=datetime.now(UTC),
                version=record.task.version + 1,
            )
            record.task = finished_task

            if status is TaskStatus.COMPLETED:
                record.result = result
                event = TaskCompleted(task=finished_task)
            elif status is TaskStatus.FAILED:
                if error is None:
                    raise TaskManagerStateError("A failed task must retain its original exception.")
                record.error = error
                event = TaskFailed(
                    task=finished_task,
                    error_type=type(error).__name__,
                )
            else:
                event = TaskCancelled(task=finished_task)

        await self._publish_lifecycle_event(task_id, event)

    async def _publish_lifecycle_event(
        self,
        task_id: UUID,
        event: object,
        *,
        notification_reserved: bool = False,
    ) -> None:
        """Publish a task event while retaining handler failures separately."""
        if not notification_reserved:
            async with self._lock:
                self._begin_notification()

        token = self._notification_context.set(True)

        try:
            await self._event_bus.publish(event)  # type: ignore[arg-type]

        except asyncio.CancelledError:
            raise

        except Exception as error:
            async with self._lock:
                record = self._records.get(task_id)
                if record is not None:
                    record.notification_errors.append(error)

        finally:
            self._notification_context.reset(token)
            await self._finish_notification()

    def _begin_notification(self) -> None:
        """Track a notification before releasing the manager lock."""
        self._active_notifications += 1
        self._drained.clear()

    async def _finish_notification(self) -> None:
        """Finish notification tracking and signal when all notifications drain."""
        async with self._lock:
            self._active_notifications -= 1
            if self._active_notifications == 0:
                self._drained.set()

    def _require_running(self) -> None:
        """Require the manager to be accepting new submissions."""
        if self._status is not TaskManagerStatus.RUNNING:
            raise TaskManagerStateError(
                f"Task submission requires RUNNING state; current state is '{self._status.value}'."
            )

    def _require_readable(self) -> None:
        """Allow task-history inspection while running, stopping, or stopped."""
        if self._status not in (
            TaskManagerStatus.RUNNING,
            TaskManagerStatus.STOPPING,
            TaskManagerStatus.STOPPED,
        ):
            raise TaskManagerStateError(
                f"Task inspection is unavailable in '{self._status.value}' state."
            )

    async def _handle_session_closed(self, event: SessionClosed) -> None:
        """Cancel every non-terminal task owned by the closed session.

        The closed-session identifier is recorded before examining tasks. This
        prevents a concurrent submit_task() call from attaching new work to a
        session whose closure event has already been observed.
        """
        session_id = event.session.session_id

        async with self._lock:
            if self._status not in (
                TaskManagerStatus.RUNNING,
                TaskManagerStatus.STOPPING,
            ):
                return

            self._closed_session_ids.add(session_id)
            task_ids = tuple(
                task_id
                for task_id, record in self._records.items()
                if record.task.session_id == session_id
                and record.task.status in (TaskStatus.PENDING, TaskStatus.RUNNING)
            )
            self._begin_notification()

        token = self._notification_context.set(True)
        try:
            for task_id in task_ids:
                await self.cancel_task(task_id)
        finally:
            self._notification_context.reset(token)
            await self._finish_notification()

    @staticmethod
    def _validate_task_id(task_id: UUID) -> None:
        """Require a UUID task identifier."""
        if not isinstance(task_id, UUID):
            raise TypeError("Task identifiers must be UUID instances.")

    @staticmethod
    def _validate_operation(operation: TaskOperation) -> None:
        """Require an asynchronous callable that accepts no required arguments."""
        if not callable(operation):
            raise InvalidTaskDefinitionError("Task operation must be an asynchronous callable.")

        is_async_operation = inspect.iscoroutinefunction(operation) or inspect.iscoroutinefunction(
            type(operation).__call__
        )
        if not is_async_operation:
            raise InvalidTaskDefinitionError("Task operation must be asynchronous.")

        try:
            inspect.signature(operation).bind()
        except (TypeError, ValueError) as error:
            raise InvalidTaskDefinitionError(
                "Task operation must be callable without required arguments."
            ) from error

    @staticmethod
    def _validate_limit(value: int, field_name: str) -> None:
        """Require a positive integer execution capacity."""
        if type(value) is not int or value < 1:
            raise InvalidTaskDefinitionError(f"'{field_name}' must be a positive integer.")
