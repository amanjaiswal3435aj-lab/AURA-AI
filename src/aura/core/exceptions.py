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
