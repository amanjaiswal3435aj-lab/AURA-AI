# AURA AI — Event Bus and Internal Messaging

## 1. Purpose

The Event Bus and messaging contracts provide communication
mechanisms between AURA application components.

They reduce direct dependencies between services and support
structured internal communication.

## 2. Event Contract

The Event base class provides immutable event metadata:

- event_id
- occurred_at
- correlation_id
- causation_id

Event timestamps must be timezone-aware.

Application-specific events should use frozen dataclasses
that inherit from Event.

Example:

    @dataclass(frozen=True, slots=True)
    class DatabaseConnected(Event):
        database_name: str

## 3. Event Bus

EventBus implements the LifecycleComponent contract.

Its states are:

- CREATED
- RUNNING
- STOPPING
- STOPPED

Supported operations:

- start()
- stop()
- subscribe()
- unsubscribe()
- publish()

## 4. Subscription and Delivery

Handlers must be asynchronous callables.

Subscriptions target Event subclasses.

A subscription to a base event also receives its subclasses.

Duplicate registration of the same handler for the same event
type is rejected.

Handlers execute sequentially in subscription order for each
individual publication.

Concurrent publications are supported independently.

Each publication uses a snapshot of matching subscriptions.
Changes to subscriptions affect subsequent publications.

## 5. Failure Handling

An ordinary handler exception does not prevent remaining
handlers from receiving the event.

Failures are collected and reported through EventDispatchError
after the dispatch attempt completes.

Cancellation is propagated and is not silently converted into
an ordinary handler failure.

## 6. Graceful Shutdown

When shutdown begins:

1. The Event Bus enters STOPPING.
2. New publications are rejected.
3. Existing publications are allowed to finish.
4. The Event Bus clears subscriptions.
5. The Event Bus enters STOPPED.

Shutdown can be retried after cancellation.

An event handler cannot directly stop its own Event Bus because
that would cause shutdown to wait for the publication containing
that handler.

## 7. Internal Messaging Contracts

MessageEnvelope[T] provides an immutable generic message envelope.

Metadata includes:

- message_id
- sent_at
- correlation_id
- causation_id
- sender

The payload is generic and can represent application-defined data.

Message timestamps must be timezone-aware.

The sender is optional, but when supplied it must be non-empty.

MessageHandler[T] defines an asynchronous message-handling
interface.

MessageSender defines an asynchronous sending interface.

These are communication contracts, not a transport implementation.

## 8. Application Integration

Application owns one shared EventBus instance.

The instance is registered in ServiceRegistry and exposed through:

    application.event_bus

It can also be resolved through:

    application.resolve_service(EventBus)

The Event Bus is registered as the first lifecycle component.

Consequently:

- It starts before other application components.
- Other components can publish events during startup.
- Other components can publish events during shutdown.
- It stops after other application components.

Startup rollback also shuts down the Event Bus.

## 9. Exception Contracts

Event-related exceptions include:

- EventBusError
- EventBusStateError
- EventSubscriptionError
- DuplicateEventSubscriptionError
- EventDispatchError

They belong to the application-level exception hierarchy.

## 10. Current Boundaries

The current implementation provides in-process asynchronous
event delivery.

It does not provide:

- Persistent event storage.
- Distributed event delivery.
- Cross-process messaging.
- Guaranteed delivery after application termination.
- A message broker.
- Request/response transport.
- Automatic retry of failed event handlers.

These capabilities require separate reliability and persistence
decisions.

## 11. Testing

The Event Bus tests cover:

- State transitions.
- Subscription validation.
- Duplicate subscriptions.
- Exact and inherited event delivery.
- Handler ordering.
- Sequential handler execution.
- Handler failure isolation.
- Failure aggregation.
- Subscription removal.
- Active publication snapshots.
- Graceful shutdown.
- Cancellation.
- Publication tracking.

Messaging tests cover:

- Payload validation.
- Unique message identifiers.
- UTC timestamps.
- Timezone-aware timestamps.
- Correlation and causation metadata.
- Optional sender information.
- Sender validation.
- Envelope immutability.
