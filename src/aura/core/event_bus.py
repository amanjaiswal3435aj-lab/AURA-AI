"""Asynchronous event bus for AURA AI."""

import asyncio
import inspect
import math
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TypeVar
from uuid import UUID, uuid4

from aura.core.events import Event, EventHandler
from aura.core.exceptions import (
    DuplicateEventSubscriptionError,
    EventBusStateError,
    EventDispatchError,
    EventSubscriptionError,
)

EventT = TypeVar("EventT", bound=Event)


class EventBusState(StrEnum):
    """Supported event bus lifecycle states."""

    CREATED = "created"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class Subscription:
    """Identifies an event handler subscription."""

    subscription_id: UUID
    event_type: type[Event]


@dataclass(frozen=True, slots=True)
class _HandlerRegistration:
    """Internal event handler registration."""

    subscription: Subscription
    handler: Callable[[Event], Awaitable[None]]


class EventBus:
    """Publish events to asynchronously registered handlers.

    Handlers execute sequentially in subscription order.

    A publication uses a snapshot of matching subscriptions. Changes
    to subscriptions do not modify an already-running publication.

    The bus accepts subscriptions before or during RUNNING. It stops
    accepting new subscriptions and publications when shutdown begins.
    """

    name = "event_bus"

    def __init__(self, *, shutdown_timeout_seconds: float = 5.0) -> None:
        if (
            isinstance(shutdown_timeout_seconds, bool)
            or not isinstance(shutdown_timeout_seconds, (int, float))
            or not math.isfinite(shutdown_timeout_seconds)
            or shutdown_timeout_seconds <= 0
        ):
            raise ValueError("shutdown_timeout_seconds must be a finite positive number.")

        self._shutdown_timeout_seconds = float(shutdown_timeout_seconds)
        self._state = EventBusState.CREATED
        self._subscriptions: list[_HandlerRegistration] = []

        self._lock = asyncio.Lock()
        self._drained = asyncio.Event()
        self._drained.set()

        self._active_publications = 0
        self._active_tasks: dict[asyncio.Task[object], int] = {}

    @property
    def state(self) -> EventBusState:
        """Return the current event bus state."""
        return self._state

    @property
    def subscription_count(self) -> int:
        """Return the number of currently registered subscriptions."""
        return len(self._subscriptions)

    @property
    def active_publications(self) -> int:
        """Return the number of publications currently being dispatched."""
        return self._active_publications

    async def start(self) -> None:
        """Activate event delivery."""
        async with self._lock:
            if self._state is not EventBusState.CREATED:
                raise EventBusStateError(f"Cannot start event bus in '{self._state.value}' state.")

            self._state = EventBusState.RUNNING

    async def stop(self) -> None:
        """Stop accepting events and wait a bounded time for publications.

        A timeout leaves the bus in STOPPING and preserves subscriptions.
        Active publications are not cancelled. A later call can complete
        shutdown after the publications have drained.
        """
        current_task = asyncio.current_task()

        async with self._lock:
            if current_task is not None and current_task in self._active_tasks:
                raise EventBusStateError(
                    "The event bus cannot be stopped from one of its own "
                    "event handlers because shutdown would wait for itself."
                )

            if self._state is EventBusState.STOPPED:
                return

            if self._state is EventBusState.CREATED:
                self._state = EventBusState.STOPPED
                self._subscriptions.clear()
                return

            if self._state is EventBusState.RUNNING:
                self._state = EventBusState.STOPPING

            elif self._state is not EventBusState.STOPPING:
                raise EventBusStateError(f"Cannot stop event bus in '{self._state.value}' state.")

        try:
            await asyncio.wait_for(
                self._drained.wait(),
                timeout=self._shutdown_timeout_seconds,
            )
        except TimeoutError as exc:
            raise EventBusStateError(
                "Event bus shutdown timed out after "
                f"{self._shutdown_timeout_seconds:g} seconds with "
                f"{self._active_publications} active publication(s). "
                "The bus remains in STOPPING; retry shutdown after they drain."
            ) from exc

        async with self._lock:
            if self._state is EventBusState.STOPPED:
                return

            if self._active_publications != 0:
                raise EventBusStateError(
                    "Event bus drain signal was set while publications remained active."
                )

            self._subscriptions.clear()
            self._state = EventBusState.STOPPED

    def subscribe(
        self,
        event_type: type[EventT],
        handler: EventHandler[EventT],
    ) -> Subscription:
        """Subscribe an asynchronous handler to an event type.

        Handlers subscribed to a base event also receive its subclasses.
        Duplicate registration of the same handler for the same event
        type is rejected.
        """
        self._validate_event_type(event_type)
        self._validate_handler(handler)

        if self._state not in (
            EventBusState.CREATED,
            EventBusState.RUNNING,
        ):
            raise EventBusStateError(f"Cannot subscribe while event bus is '{self._state.value}'.")

        if any(
            registration.subscription.event_type is event_type and registration.handler is handler
            for registration in self._subscriptions
        ):
            raise DuplicateEventSubscriptionError(
                f"Handler is already subscribed to '{event_type.__qualname__}'."
            )

        subscription = Subscription(
            subscription_id=uuid4(),
            event_type=event_type,
        )

        self._subscriptions.append(
            _HandlerRegistration(
                subscription=subscription,
                handler=handler,
            )
        )

        return subscription

    def unsubscribe(self, subscription_id: UUID) -> bool:
        """Remove a subscription by its identifier.

        Return True when a subscription was removed, otherwise False.
        """
        if self._state not in (
            EventBusState.CREATED,
            EventBusState.RUNNING,
        ):
            raise EventBusStateError(
                f"Cannot unsubscribe while event bus is '{self._state.value}'."
            )

        for index, registration in enumerate(self._subscriptions):
            if registration.subscription.subscription_id == subscription_id:
                del self._subscriptions[index]
                return True

        return False

    async def publish(self, event: Event) -> int:
        """Publish an event and execute its matching handlers.

        Handlers run sequentially. Ordinary handler exceptions are
        collected, and remaining handlers still execute.

        Return the number of successfully executed handlers.
        Raise EventDispatchError after dispatch if any handlers failed.
        """
        if not isinstance(event, Event):
            raise TypeError("Published objects must inherit from Event.")

        current_task = asyncio.current_task()

        async with self._lock:
            if self._state is not EventBusState.RUNNING:
                raise EventBusStateError(
                    f"Cannot publish while event bus is '{self._state.value}'."
                )

            matching_handlers = tuple(
                registration
                for registration in self._subscriptions
                if isinstance(event, registration.subscription.event_type)
            )

            self._active_publications += 1
            self._drained.clear()

            if current_task is not None:
                self._active_tasks[current_task] = self._active_tasks.get(current_task, 0) + 1

        failures: list[tuple[str, Exception]] = []
        successful_handlers = 0

        try:
            for registration in matching_handlers:
                try:
                    await registration.handler(event)
                    successful_handlers += 1

                except asyncio.CancelledError:
                    raise

                except Exception as error:
                    handler_name = getattr(
                        registration.handler,
                        "__qualname__",
                        type(registration.handler).__qualname__,
                    )

                    failures.append((handler_name, error))

        finally:
            async with self._lock:
                self._active_publications -= 1

                if current_task is not None:
                    task_count = self._active_tasks[current_task] - 1

                    if task_count:
                        self._active_tasks[current_task] = task_count
                    else:
                        del self._active_tasks[current_task]

                if self._active_publications == 0:
                    self._drained.set()

        if failures:
            raise EventDispatchError(type(event), tuple(failures))

        return successful_handlers

    @staticmethod
    def _validate_event_type(event_type: object) -> None:
        """Validate that a subscription targets an Event subclass."""
        if not isinstance(event_type, type) or not issubclass(event_type, Event):
            raise EventSubscriptionError("Subscriptions must target Event subclasses.")

    @staticmethod
    def _validate_handler(handler: object) -> None:
        """Validate that a handler is an asynchronous callable."""
        if not callable(handler):
            raise EventSubscriptionError("Event handlers must be asynchronous callables.")

        is_async_handler = inspect.iscoroutinefunction(handler) or inspect.iscoroutinefunction(
            type(handler).__call__
        )

        if not is_async_handler:
            raise EventSubscriptionError(
                "Event handlers must implement an asynchronous call method."
            )
