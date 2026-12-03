# Task Management

## Purpose

The TaskManager accepts application-defined asynchronous operations, tracks
immutable task snapshots, enforces bounded execution, and publishes typed
lifecycle events. It is an application service, not an unrestricted command
or code execution facility.

## Application ownership and dependencies

Application owns one shared TaskManager. Its dependencies are:

- EventBus, for typed lifecycle notifications.
- SessionManager, for validating session ownership and reacting to session
  closure.

The core startup order is EventBus, StateManager, SessionManager, TaskManager,
then application components. Shutdown reverses this order, so TaskManager
finishes task coordination while EventBus and SessionManager are still alive.

The service is available through `application.task_manager` and
`application.resolve_service(TaskManager)`.

## Session association

A task may be submitted with an optional `session_id`. When TaskManager is
constructed with a SessionManager, submission requires that the referenced
session is active. A task without a `session_id` is application-scoped and is
not cancelled by session closure.

TaskManager subscribes to `SessionClosed`. When a session closes, all its
non-terminal tasks are asked to cancel. Tasks associated with other sessions
are unaffected. Closed session identifiers are remembered for the lifetime
of the TaskManager to close the validation/registration race: if session
closure is observed before a task is committed, that submission is rejected;
if the task is committed first, the closure handler finds and cancels it.

The task manager removes its event subscription when shutdown begins. Events
already captured by an EventBus publication are safe: callbacks are tracked
while the manager is stopping and become no-ops after it has stopped.

For standalone tests or isolated use, `TaskManager(event_bus)` remains
supported without a SessionManager. In that mode, the caller is responsible
for the validity and lifecycle of any optional session identifier.

## Lifecycle and execution

Task states are `PENDING`, `RUNNING`, `COMPLETED`, `FAILED`, and `CANCELLED`.
The manager bounds concurrent execution and pending admission. It retains task
snapshots and stores completed results, original operation exceptions, and
notification failures separately.

Individual task cancellation and shutdown policies are coordinated with
worker cleanup. Shutdown supports draining accepted work, cancelling pending
work, or cancelling all non-terminal work.

## Events

The manager publishes `TaskSubmitted`, `TaskStarted`, `TaskCompleted`,
`TaskFailed`, and `TaskCancelled`. A task's committed state is authoritative;
a notification-handler failure is recorded separately and does not rewrite
the task outcome.

## Trust and execution boundary

Only application-defined asynchronous callables may be submitted. TaskManager
does not interpret shell commands, arbitrary source strings, or LLM-generated
instructions as executable work. Permission checks and approval decisions
remain outside TaskManager and must be completed by the trusted application
operation that submits work.

## Persistence boundary

Task records, results, exception objects, and closed-session identifiers are
in-memory and live for the TaskManager instance. This milestone does not add
persistent task history, process recovery, or cross-process execution.

## Public API and operational behavior

The TaskManager exposes the following operations:

- `start()` and `stop(policy=...)` manage the component lifecycle.
- `submit_task(name, operation, session_id=None)` registers an application-defined
  zero-argument asynchronous callable and returns its Task snapshot.
- `get_task(task_id)` retrieves one task; `list_tasks(status=None)` lists all
  tasks or filters them by lifecycle status.
- `wait_for_task(task_id)` waits for a terminal task snapshot.
- `cancel_task(task_id)` requests cancellation and reports whether a new request
  was accepted; terminal or already-requested tasks are not cancelled again.
- `get_task_result(task_id)` retrieves a successful result; `get_task_error(task_id)`
  retrieves the original operation exception for a failed task.
- `get_task_notification_errors(task_id)` returns notification failures kept
  separately from the task operation outcome.

Read-only properties expose manager status, concurrency and pending-capacity
limits, total and pending task counts, active execution count, cancelled task
count, and active notification count.

### Capacity and shutdown policies

The default limits are two concurrent operations and fifty pending tasks.
A submission that exceeds pending capacity is rejected rather than dropped.

- `DRAIN` rejects new submissions and allows accepted tasks to finish.
- `CANCEL_PENDING` cancels tasks that have not started and allows running
  operations to finish.
- `CANCEL_ALL` requests cancellation of pending and running non-terminal tasks.

Shutdown waits for accepted work and required lifecycle notification coordination.
If the shutdown caller is cancelled while waiting, the manager retains its state
so shutdown can be retried; task operations are not silently abandoned.

## Verification

Session integration is covered by `tests/unit/test_task_session_integration.py`.
The full application test suite and `scripts/verify.ps1` remain the release
verification path.