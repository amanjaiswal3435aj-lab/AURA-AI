"""Asynchronous application lifecycle management."""

import asyncio
import inspect
from enum import StrEnum
from typing import Protocol

from aura.core.exceptions import (
    ComponentRegistrationError,
    InvalidLifecycleTransitionError,
    LifecycleShutdownError,
    LifecycleStartupError,
)


class LifecycleState(StrEnum):
    """Supported application lifecycle states."""

    CREATED = "created"
    STARTING = "starting"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class LifecycleComponent(Protocol):
    """Contract implemented by components managed by AURA."""

    @property
    def name(self) -> str:
        """Return the unique component name."""
        ...

    async def start(self) -> None:
        """Initialize the component."""
        ...

    async def stop(self) -> None:
        """Release the component's resources."""
        ...


class LifecycleManager:
    """Register, initialize, and shut down application components.

    Components are initialized in registration order and stopped in
    reverse registration order.

    A manager instance is single-use. Create a new manager for a new
    application lifecycle.
    """

    def __init__(self) -> None:
        self._state = LifecycleState.CREATED

        self._components: list[LifecycleComponent] = []
        self._active_components: list[LifecycleComponent] = []
        self._pending_cleanup_components: list[LifecycleComponent] = []

        self._lock = asyncio.Lock()

    @property
    def state(self) -> LifecycleState:
        """Return the current lifecycle state."""
        return self._state

    @property
    def component_names(self) -> tuple[str, ...]:
        """Return registered component names in registration order."""
        return tuple(component.name for component in self._components)

    @property
    def active_component_names(self) -> tuple[str, ...]:
        """Return components whose startup completed successfully."""
        return tuple(component.name for component in self._active_components)

    @property
    def pending_cleanup_component_names(self) -> tuple[str, ...]:
        """Return components whose cleanup failed and may be retried."""
        return tuple(component.name for component in self._pending_cleanup_components)

    def register(self, component: LifecycleComponent) -> None:
        """Register a component before application startup.

        Each component must provide a unique, non-empty name and
        asynchronous start() and stop() methods.
        """
        self._require_state(
            "register a component",
            (LifecycleState.CREATED,),
        )

        name = getattr(component, "name", None)

        if not isinstance(name, str) or not name.strip():
            raise ComponentRegistrationError(
                "A lifecycle component must have a non-empty string name."
            )

        start_method = getattr(component, "start", None)
        stop_method = getattr(component, "stop", None)

        if not callable(start_method) or not inspect.iscoroutinefunction(start_method):
            raise ComponentRegistrationError(f"Component '{name}' must implement async start().")

        if not callable(stop_method) or not inspect.iscoroutinefunction(stop_method):
            raise ComponentRegistrationError(f"Component '{name}' must implement async stop().")

        if any(existing.name == name for existing in self._components):
            raise ComponentRegistrationError(f"A component named '{name}' is already registered.")

        self._components.append(component)

    async def start(self) -> None:
        """Initialize all registered components in registration order."""
        async with self._lock:
            self._require_state(
                "start the application",
                (LifecycleState.CREATED,),
            )

            self._state = LifecycleState.STARTING
            attempted_components: list[LifecycleComponent] = []

            for component in self._components:
                # Include the component before calling start().
                # Its start operation may partially initialize resources
                # before raising an exception.
                attempted_components.append(component)

                try:
                    await component.start()

                except asyncio.CancelledError as cancellation:
                    (
                        failures,
                        cleanup_cancellation,
                        pending_components,
                    ) = await self._stop_components(attempted_components)

                    self._record_pending_cleanup(pending_components)
                    self._active_components.clear()
                    self._state = LifecycleState.FAILED

                    self._add_cleanup_notes(
                        cancellation,
                        failures,
                        cleanup_cancellation,
                    )
                    raise

                except Exception as error:
                    (
                        failures,
                        cleanup_cancellation,
                        pending_components,
                    ) = await self._stop_components(attempted_components)

                    self._record_pending_cleanup(pending_components)
                    self._active_components.clear()
                    self._state = LifecycleState.FAILED

                    if cleanup_cancellation is not None:
                        cleanup_cancellation.add_note(
                            f"Startup also failed in component '{component.name}': {error!r}"
                        )
                        self._add_cleanup_notes(
                            cleanup_cancellation,
                            failures,
                            None,
                        )
                        raise cleanup_cancellation from error

                    cleanup_errors = tuple(
                        (failed_component.name, failure) for failed_component, failure in failures
                    )

                    raise LifecycleStartupError(
                        component_name=component.name,
                        cause=error,
                        cleanup_errors=cleanup_errors,
                    ) from error

                self._active_components.append(component)

            self._state = LifecycleState.RUNNING

    async def shutdown(self) -> None:
        """Stop active components in reverse order.

        All cleanup operations are attempted even when individual
        components fail. Failed cleanup operations can be retried by
        calling shutdown() again.
        """
        async with self._lock:
            if self._state is LifecycleState.STOPPED:
                return

            if self._state is LifecycleState.CREATED:
                self._state = LifecycleState.STOPPED
                return

            self._require_state(
                "shut down the application",
                (LifecycleState.RUNNING, LifecycleState.FAILED),
            )

            self._state = LifecycleState.STOPPING

            components_to_stop = (
                self._active_components
                if self._active_components
                else self._pending_cleanup_components
            )

            failures, cleanup_cancellation, pending_components = await self._stop_components(
                components_to_stop
            )

            self._active_components.clear()
            self._record_pending_cleanup(pending_components)

            if cleanup_cancellation is not None:
                self._state = LifecycleState.FAILED

                self._add_cleanup_notes(
                    cleanup_cancellation,
                    failures,
                    None,
                )
                raise cleanup_cancellation

            if failures:
                self._state = LifecycleState.FAILED

                cleanup_errors = tuple((component.name, error) for component, error in failures)

                raise LifecycleShutdownError(cleanup_errors)

            self._state = LifecycleState.STOPPED

    async def _stop_components(
        self,
        components: list[LifecycleComponent],
    ) -> tuple[
        list[tuple[LifecycleComponent, BaseException]],
        asyncio.CancelledError | None,
        list[LifecycleComponent],
    ]:
        """Stop dependents before dependencies and preserve dependencies on failure.

        Stop in reverse registration order. When a component fails to stop or
        cleanup is cancelled, do not stop any earlier-registered component:
        those components may still be required by the component being retained.
        The returned pending list remains in registration order so a later
        shutdown attempt retries the failed component before its dependencies.
        """
        failures: list[tuple[LifecycleComponent, BaseException]] = []
        cancellation: asyncio.CancelledError | None = None
        pending_components: list[LifecycleComponent] = []

        for index in range(len(components) - 1, -1, -1):
            component = components[index]

            try:
                await component.stop()

            except asyncio.CancelledError as error:
                failures.append((component, error))
                cancellation = error
                pending_components = list(components[: index + 1])
                break

            except Exception as error:
                failures.append((component, error))
                pending_components = list(components[: index + 1])
                break

        return failures, cancellation, pending_components

    def _record_pending_cleanup(
        self,
        components: list[LifecycleComponent],
    ) -> None:
        """Remember the failed component and every dependency retained for safety."""
        self._pending_cleanup_components = list(components)

    def _add_cleanup_notes(
        self,
        primary_error: BaseException,
        failures: list[tuple[LifecycleComponent, BaseException]],
        cleanup_cancellation: asyncio.CancelledError | None,
    ) -> None:
        """Attach cleanup failure details without hiding the primary error."""
        if failures:
            details = "; ".join(f"{component.name}: {error!r}" for component, error in failures)
            primary_error.add_note(f"Additional lifecycle cleanup failures: {details}")

        if cleanup_cancellation is not None and cleanup_cancellation is not primary_error:
            primary_error.add_note("An additional cancellation occurred during lifecycle cleanup.")

    def _require_state(
        self,
        operation: str,
        expected_states: tuple[LifecycleState, ...],
    ) -> None:
        """Validate that an operation is allowed in the current state."""
        if self._state not in expected_states:
            raise InvalidLifecycleTransitionError(
                operation=operation,
                current_state=self._state,
                expected_states=expected_states,
            )
