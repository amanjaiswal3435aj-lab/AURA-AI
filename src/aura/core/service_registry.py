"""Dependency-aware service registration and resolution for AURA AI."""

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TypeVar, cast

from aura.core.exceptions import (
    CircularServiceDependencyError,
    DuplicateServiceRegistrationError,
    MissingServiceDependencyError,
    ServiceInitializationError,
    ServiceNotRegisteredError,
    ServiceRegistryError,
)

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class _ServiceRegistration:
    """Internal definition of a registered service."""

    factory: Callable[..., object]
    dependencies: tuple[type[object], ...]


class ServiceRegistry:
    """Register, construct, and resolve singleton services.

    Factories declare their dependencies explicitly. Dependencies are
    constructed before the services that require them.

    The registry becomes immutable after its first resolution attempt.
    """

    def __init__(self) -> None:
        self._registrations: dict[type[object], _ServiceRegistration] = {}
        self._instances: dict[type[object], object] = {}

        self._resolution_started = False
        self._lock = threading.RLock()

    @property
    def registered_keys(self) -> tuple[type[object], ...]:
        """Return registered service keys in registration order."""
        with self._lock:
            return tuple(self._registrations)

    @property
    def resolved_keys(self) -> tuple[type[object], ...]:
        """Return service keys whose instances have been constructed."""
        with self._lock:
            return tuple(key for key in self._registrations if key in self._instances)

    def register_instance(self, key: type[T], instance: T) -> None:
        """Register an already-created singleton instance."""
        with self._lock:
            self._ensure_registration_allowed()
            self._validate_key(key)

            if instance is None:
                raise ServiceRegistryError(
                    f"Cannot register None for service '{key.__qualname__}'."
                )

            try:
                matches_key = isinstance(instance, key)
            except TypeError:
                # Non-runtime-checkable Protocols cannot be checked with
                # isinstance(). Their contract is enforced by their consumers.
                matches_key = True

            if not matches_key:
                raise ServiceRegistryError(
                    f"Instance registered for '{key.__qualname__}' "
                    f"has incompatible type '{type(instance).__qualname__}'."
                )

            self._ensure_key_available(key)

            self._registrations[key] = _ServiceRegistration(
                factory=lambda instance=instance: instance,
                dependencies=(),
            )
            self._instances[key] = instance

    def register_factory(
        self,
        key: type[T],
        factory: Callable[..., T],
        *,
        dependencies: tuple[type[object], ...] = (),
    ) -> None:
        """Register a factory and its explicitly declared dependencies.

        Dependencies are supplied to the factory as positional arguments
        in the order declared.
        """
        with self._lock:
            self._ensure_registration_allowed()
            self._validate_key(key)

            if not callable(factory):
                raise ServiceRegistryError(f"Factory for '{key.__qualname__}' must be callable.")

            dependency_keys = tuple(dependencies)

            for dependency in dependency_keys:
                self._validate_key(dependency)

            if len(set(dependency_keys)) != len(dependency_keys):
                raise ServiceRegistryError(
                    f"Service '{key.__qualname__}' declares duplicate dependencies."
                )

            self._ensure_key_available(key)

            self._registrations[key] = _ServiceRegistration(
                factory=cast(Callable[..., object], factory),
                dependencies=dependency_keys,
            )

    def resolve(self, key: type[T]) -> T:
        """Resolve a service and construct its dependencies when necessary."""
        with self._lock:
            self._resolution_started = True
            return cast(T, self._resolve(key, ()))

    def resolve_all(self) -> Mapping[type[object], object]:
        """Resolve every registered service in dependency order.

        The dependency graph is validated before any factories execute.
        The returned mapping cannot be modified.
        """
        with self._lock:
            self._resolution_started = True

            ordered_keys = self.initialization_order()

            for key in ordered_keys:
                self._resolve(key, ())

            return MappingProxyType(dict(self._instances))

    def initialization_order(self) -> tuple[type[object], ...]:
        """Return the dependency-safe service initialization order.

        Registration order is preserved wherever dependencies do not
        impose another ordering requirement.
        """
        with self._lock:
            ordered: list[type[object]] = []
            visiting: list[type[object]] = []
            visited: set[type[object]] = set()

            def visit(key: type[object]) -> None:
                if key in visited:
                    return

                if key in visiting:
                    cycle_start = visiting.index(key)
                    cycle = tuple(visiting[cycle_start:] + [key])
                    raise CircularServiceDependencyError(cycle)

                registration = self._registrations.get(key)

                if registration is None:
                    if visiting:
                        raise MissingServiceDependencyError(
                            visiting[-1],
                            key,
                        )

                    raise ServiceNotRegisteredError(key)

                visiting.append(key)

                for dependency in registration.dependencies:
                    visit(dependency)

                visiting.pop()
                visited.add(key)
                ordered.append(key)

            for registered_key in self._registrations:
                visit(registered_key)

            return tuple(ordered)

    def validate(self) -> None:
        """Validate all registrations and their dependency graph."""
        self.initialization_order()

    def _resolve(
        self,
        key: type[object],
        dependency_path: tuple[type[object], ...],
    ) -> object:
        """Construct a service recursively while preserving singleton identity."""
        if key in self._instances:
            return self._instances[key]

        if key in dependency_path:
            cycle_start = dependency_path.index(key)
            cycle = dependency_path[cycle_start:] + (key,)
            raise CircularServiceDependencyError(cycle)

        registration = self._registrations.get(key)

        if registration is None:
            if dependency_path:
                raise MissingServiceDependencyError(
                    dependency_path[-1],
                    key,
                )

            raise ServiceNotRegisteredError(key)

        current_path = dependency_path + (key,)

        dependency_instances = [
            self._resolve(dependency, current_path) for dependency in registration.dependencies
        ]

        try:
            instance = registration.factory(*dependency_instances)

        except Exception as error:
            raise ServiceInitializationError(key, error) from error

        if instance is None:
            error = TypeError(f"Factory for '{key.__qualname__}' returned None.")
            raise ServiceInitializationError(key, error) from error

        try:
            matches_key = isinstance(instance, key)
        except TypeError:
            matches_key = True

        if not matches_key:
            error = TypeError(
                f"Factory for '{key.__qualname__}' returned "
                f"incompatible type '{type(instance).__qualname__}'."
            )
            raise ServiceInitializationError(key, error) from error

        self._instances[key] = instance

        return instance

    def _ensure_registration_allowed(self) -> None:
        """Prevent registration changes after resolution begins."""
        if self._resolution_started:
            raise ServiceRegistryError(
                "Services cannot be registered after resolution has started."
            )

    def _ensure_key_available(self, key: type[object]) -> None:
        """Reject duplicate service keys."""
        if key in self._registrations:
            raise DuplicateServiceRegistrationError(
                f"Service '{key.__qualname__}' is already registered."
            )

    @staticmethod
    def _validate_key(key: object) -> None:
        """Ensure a service key is a Python class or Protocol."""
        if not isinstance(key, type):
            raise ServiceRegistryError("Service keys must be Python classes or Protocol types.")
