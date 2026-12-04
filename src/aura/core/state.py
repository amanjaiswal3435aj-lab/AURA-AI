"""Centralized asynchronous application state management for AURA AI."""

import asyncio
from collections.abc import Mapping
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import TypeVar

from aura.core.event_bus import EventBus
from aura.core.events import Event
from aura.core.exceptions import (
    InvalidStateKeyError,
    StateManagerStateError,
    StateVersionConflictError,
)

T = TypeVar("T")


class StateManagerStatus(StrEnum):
    """Supported State Manager lifecycle states."""

    CREATED = "created"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class StateSnapshot:
    """Read-only snapshot of application state at a specific version."""

    version: int
    values: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class StateChanged(Event):
    """Event published after a successful application state update."""

    version: int
    changed_keys: tuple[str, ...]
    snapshot: StateSnapshot


class StateManager:
    """Manage application runtime state with atomic asynchronous updates.

    Each successful update increments the state version exactly once.
    State-change events are published after the internal state lock is
    released, allowing handlers to safely read or update application state.

    Snapshots expose a read-only mapping containing detached copies of
    stored values.

    The manager is a single-use lifecycle component.
    """

    name = "state_manager"

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

        self._status = StateManagerStatus.CREATED
        self._values: dict[str, object] = {}
        self._version = 0

        self._lock = asyncio.Lock()
        self._drained = asyncio.Event()
        self._drained.set()

        self._active_notifications = 0

        # Tracks whether the current execution context is publishing
        # a notification from this StateManager.
        #
        # ContextVar also propagates this marker to child tasks created
        # by notification handlers.
        self._notification_context: ContextVar[bool] = ContextVar(
            f"aura_state_notification_{id(self)}",
            default=False,
        )

    @property
    def status(self) -> StateManagerStatus:
        """Return the current State Manager lifecycle status."""
        return self._status

    @property
    def version(self) -> int:
        """Return the current state version."""
        return self._version

    @property
    def active_notifications(self) -> int:
        """Return the number of state-change notifications in progress."""
        return self._active_notifications

    async def start(self) -> None:
        """Activate state mutation and event notifications."""
        async with self._lock:
            if self._status is not StateManagerStatus.CREATED:
                raise StateManagerStateError(
                    f"Cannot start State Manager in '{self._status.value}' state."
                )

            if self._event_bus.state.value != "running":
                raise StateManagerStateError(
                    "Event Bus must be running before the State Manager starts."
                )

            self._status = StateManagerStatus.RUNNING

    async def stop(self) -> None:
        """Reject new mutations and wait for active notifications to finish.

        Prevent shutdown from within this manager's own notification
        handlers or child tasks created by those handlers.
        """
        if self._notification_context.get():
            raise StateManagerStateError(
                "Cannot stop State Manager from within its own state-change notification."
            )

        async with self._lock:
            if self._status is StateManagerStatus.STOPPED:
                return

            if self._status is StateManagerStatus.CREATED:
                self._status = StateManagerStatus.STOPPED
                return

            if self._status is StateManagerStatus.RUNNING:
                self._status = StateManagerStatus.STOPPING

            elif self._status is not StateManagerStatus.STOPPING:
                raise StateManagerStateError(
                    f"Cannot stop State Manager in '{self._status.value}' state."
                )

        await self._drained.wait()

        async with self._lock:
            self._status = StateManagerStatus.STOPPED

    async def get(
        self,
        key: str,
        default: T | None = None,
    ) -> object | T | None:
        """Return a detached copy of a state value."""
        self._validate_key(key)

        async with self._lock:
            value = self._values.get(key, default)
            return deepcopy(value)

    async def snapshot(self) -> StateSnapshot:
        """Return a read-only snapshot of current application state."""
        async with self._lock:
            return self._create_snapshot()

    async def set(
        self,
        key: str,
        value: object,
        *,
        expected_version: int | None = None,
    ) -> StateSnapshot:
        """Set one state value and return the resulting snapshot."""
        return await self.update(
            {key: value},
            expected_version=expected_version,
        )

    async def update(
        self,
        values: Mapping[str, object],
        *,
        expected_version: int | None = None,
    ) -> StateSnapshot:
        """Apply multiple state changes as one atomic update.

        All keys and values are validated and copied before the internal
        state is modified.

        A non-empty update that changes one or more values increments the
        version once and publishes one StateChanged event.

        If notification handlers fail, EventDispatchError is propagated.
        The state update itself remains committed.
        """
        if not isinstance(values, Mapping):
            raise TypeError("State updates must be supplied as a mapping.")

        for key in values:
            self._validate_key(key)

        copied_values = deepcopy(dict(values))

        async with self._lock:
            self._require_running()
            self._check_expected_version(expected_version)

            changed_keys = tuple(
                key
                for key, value in copied_values.items()
                if key not in self._values or self._values[key] != value
            )

            if not changed_keys:
                return self._create_snapshot()

            updated_values = dict(self._values)

            for key in changed_keys:
                updated_values[key] = copied_values[key]

            # Commit the entire update atomically.
            self._values = updated_values
            self._version += 1

            snapshot = self._create_snapshot()

            self._begin_notification()

        await self._publish_state_changed(
            StateChanged(
                version=snapshot.version,
                changed_keys=changed_keys,
                snapshot=snapshot,
            )
        )

        return snapshot

    async def delete(
        self,
        key: str,
        *,
        expected_version: int | None = None,
    ) -> bool:
        """Remove a state key and publish the resulting state change.

        Return False when the key does not exist.
        """
        self._validate_key(key)

        async with self._lock:
            self._require_running()
            self._check_expected_version(expected_version)

            if key not in self._values:
                return False

            updated_values = dict(self._values)
            del updated_values[key]

            self._values = updated_values
            self._version += 1

            snapshot = self._create_snapshot()

            self._begin_notification()

        await self._publish_state_changed(
            StateChanged(
                version=snapshot.version,
                changed_keys=(key,),
                snapshot=snapshot,
            )
        )

        return True

    def _create_snapshot(self) -> StateSnapshot:
        """Create a detached snapshot with a read-only top-level mapping."""
        copied_values = deepcopy(self._values)

        return StateSnapshot(
            version=self._version,
            values=MappingProxyType(copied_values),
        )

    def _begin_notification(self) -> None:
        """Track a state-change notification before releasing the lock."""
        self._active_notifications += 1
        self._drained.clear()

    async def _publish_state_changed(self, event: StateChanged) -> None:
        """Publish a state-change event and safely release notification tracking.

        The notification context prevents the manager from being stopped
        by one of its own event handlers or their child tasks.
        """
        token = self._notification_context.set(True)

        try:
            await self._event_bus.publish(event)
        finally:
            self._notification_context.reset(token)
            await self._finish_notification()

    async def _finish_notification(self) -> None:
        """Release notification tracking after event publication."""
        async with self._lock:
            self._active_notifications -= 1

            if self._active_notifications == 0:
                self._drained.set()

    def _require_running(self) -> None:
        """Reject state mutation outside the RUNNING state."""
        if self._status is not StateManagerStatus.RUNNING:
            raise StateManagerStateError(
                f"State mutation requires RUNNING status; current status is '{self._status.value}'."
            )

    def _check_expected_version(
        self,
        expected_version: int | None,
    ) -> None:
        """Reject updates based on outdated state versions."""
        if expected_version is not None and expected_version != self._version:
            raise StateVersionConflictError(
                expected_version=expected_version,
                current_version=self._version,
            )

    @staticmethod
    def _validate_key(key: str) -> None:
        """Validate application state keys."""
        if not isinstance(key, str) or not key.strip():
            raise InvalidStateKeyError("Application state keys must be non-empty strings.")
