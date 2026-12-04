"""Application-level exception hierarchy for AURA AI."""


class AuraError(Exception):
    """Base exception for application-level failures."""


class LifecycleError(AuraError):
    """Base exception for application lifecycle failures."""


class ComponentRegistrationError(LifecycleError):
    """Raised when a lifecycle component cannot be registered."""


class InvalidLifecycleTransitionError(LifecycleError):
    """Raised when an operation is invalid for the current lifecycle state."""

    def __init__(
        self,
        operation: str,
        current_state: object,
        expected_states: tuple[object, ...],
    ) -> None:
        self.operation = operation
        self.current_state = current_state
        self.expected_states = expected_states

        current = getattr(current_state, "value", str(current_state))
        expected = ", ".join(str(getattr(state, "value", state)) for state in expected_states)

        super().__init__(
            f"Cannot {operation} while lifecycle state is "
            f"'{current}'. Expected state(s): {expected}."
        )


class LifecycleStartupError(LifecycleError):
    """Raised when a component fails during application startup."""

    def __init__(
        self,
        component_name: str,
        cause: Exception,
        cleanup_errors: tuple[tuple[str, BaseException], ...] = (),
    ) -> None:
        self.component_name = component_name
        self.cause = cause
        self.cleanup_errors = cleanup_errors

        message = f"Component '{component_name}' failed during startup: {cause}"

        if cleanup_errors:
            message += f". Rollback also failed for {len(cleanup_errors)} component(s)."

        super().__init__(message)


class LifecycleShutdownError(LifecycleError):
    """Raised when one or more components fail during application shutdown."""

    def __init__(
        self,
        cleanup_errors: tuple[tuple[str, BaseException], ...],
    ) -> None:
        self.cleanup_errors = cleanup_errors

        details = "; ".join(f"{name}: {error}" for name, error in cleanup_errors)

        super().__init__(f"Shutdown failed for {len(cleanup_errors)} component(s): {details}")


class ServiceRegistryError(AuraError):
    """Base exception for service registry failures."""


class DuplicateServiceRegistrationError(ServiceRegistryError):
    """Raised when a service key is registered more than once."""


class ServiceNotRegisteredError(ServiceRegistryError):
    """Raised when a requested service has not been registered."""

    def __init__(self, service_key: type[object]) -> None:
        self.service_key = service_key

        super().__init__(f"Service '{service_key.__qualname__}' is not registered.")


class MissingServiceDependencyError(ServiceRegistryError):
    """Raised when a registered service depends on an unknown service."""

    def __init__(
        self,
        service_key: type[object],
        dependency_key: type[object],
    ) -> None:
        self.service_key = service_key
        self.dependency_key = dependency_key

        super().__init__(
            f"Service '{service_key.__qualname__}' requires "
            f"unregistered dependency '{dependency_key.__qualname__}'."
        )


class CircularServiceDependencyError(ServiceRegistryError):
    """Raised when service dependencies contain a cycle."""

    def __init__(
        self,
        dependency_path: tuple[type[object], ...],
    ) -> None:
        self.dependency_path = dependency_path

        path = " -> ".join(service.__qualname__ for service in dependency_path)

        super().__init__(f"Circular service dependency detected: {path}.")


class ServiceInitializationError(ServiceRegistryError):
    """Raised when a service factory fails during construction."""

    def __init__(
        self,
        service_key: type[object],
        cause: Exception,
    ) -> None:
        self.service_key = service_key
        self.cause = cause

        super().__init__(f"Failed to initialize service '{service_key.__qualname__}': {cause}")


class EventBusError(AuraError):
    """Base exception for event bus failures."""


class EventBusStateError(EventBusError):
    """Raised when an operation is invalid for the event bus state."""


class EventSubscriptionError(EventBusError):
    """Raised when an event subscription is invalid."""


class DuplicateEventSubscriptionError(EventSubscriptionError):
    """Raised when an identical handler is subscribed more than once."""


class EventDispatchError(EventBusError):
    """Raised after event delivery when one or more handlers fail."""

    def __init__(
        self,
        event_type: type[object],
        failures: tuple[tuple[str, Exception], ...],
    ) -> None:
        self.event_type = event_type
        self.failures = failures

        details = "; ".join(f"{handler}: {error!r}" for handler, error in failures)

        super().__init__(
            f"Event '{event_type.__qualname__}' failed in {len(failures)} handler(s): {details}"
        )


class StateManagerError(AuraError):
    """Base exception for application state management failures."""


class StateManagerStateError(StateManagerError):
    """Raised when a state operation is invalid for the manager lifecycle."""


class InvalidStateKeyError(StateManagerError):
    """Raised when an invalid application state key is supplied."""


class StateVersionConflictError(StateManagerError):
    """Raised when an update is based on an outdated state version."""

    def __init__(
        self,
        expected_version: int,
        current_version: int,
    ) -> None:
        self.expected_version = expected_version
        self.current_version = current_version

        super().__init__(
            f"State version conflict: expected {expected_version}, "
            f"but current version is {current_version}."
        )


class SessionManagerError(AuraError):
    """Base exception for session management failures."""


class SessionManagerStateError(SessionManagerError):
    """Raised when an operation is invalid for the manager lifecycle."""


class SessionNotFoundError(SessionManagerError):
    """Raised when an active session cannot be found."""

    def __init__(self, session_id: object) -> None:
        self.session_id = session_id

        super().__init__(f"Active session '{session_id}' was not found.")


class InvalidSessionMetadataError(SessionManagerError):
    """Raised when session metadata is invalid."""


class SessionVersionConflictError(SessionManagerError):
    """Raised when an update uses an outdated session version."""

    def __init__(
        self,
        expected_version: int,
        current_version: int,
    ) -> None:
        self.expected_version = expected_version
        self.current_version = current_version

        super().__init__(
            f"Session version conflict: expected {expected_version}, "
            f"but current version is {current_version}."
        )


class SessionShutdownError(SessionManagerError):
    """Raised when session closure notifications fail during shutdown."""

    def __init__(
        self,
        failures: tuple[tuple[object, Exception], ...],
    ) -> None:
        self.failures = failures

        details = "; ".join(f"{session_id}: {error!r}" for session_id, error in failures)

        super().__init__(
            f"Session shutdown encountered {len(failures)} notification failure(s): {details}"
        )


class TaskManagerError(AuraError):
    """Base exception for task management failures."""


class InvalidTaskDefinitionError(TaskManagerError):
    """Raised when a task definition contains invalid data."""


class TaskManagerStateError(TaskManagerError):
    """Raised when an operation is invalid for the Task Manager lifecycle."""


class TaskNotFoundError(TaskManagerError):
    """Raised when a requested task does not exist."""

    def __init__(self, task_id: object) -> None:
        self.task_id = task_id

        super().__init__(f"Task '{task_id}' was not found.")


class TaskCapacityError(TaskManagerError):
    """Raised when the maximum pending task capacity is reached."""

    def __init__(
        self,
        max_pending_tasks: int,
    ) -> None:
        self.max_pending_tasks = max_pending_tasks

        super().__init__(f"Task capacity reached. Maximum pending tasks: {max_pending_tasks}.")


class TaskResultNotAvailableError(TaskManagerError):
    """Raised when a task result or error is not yet available."""

    def __init__(self, task_id: object, status: object) -> None:
        self.task_id = task_id
        self.status = status
        status_value = getattr(status, "value", str(status))
        super().__init__(
            f"No terminal result is available for task '{task_id}' in '{status_value}' state."
        )
