# AURA AI — Application State Management

## 1. Purpose

The State Manager provides centralized management of AURA's runtime application state.

It allows application components to read, update, delete, and observe shared state through a controlled asynchronous interface.

The State Manager is responsible for:

- Centralized runtime state storage.
- Controlled state access and mutation.
- Atomic updates.
- State version tracking.
- Optimistic concurrency control.
- Read-only state snapshots.
- State-change event publication.
- Graceful shutdown and notification tracking.

The State Manager is an in-memory runtime service. It does not replace application configuration, database persistence, conversation history, or persistent memory.

## 2. Architectural Position

The State Manager is a core application service.

Its dependencies are:

- EventBus: publishes state-change notifications.
- asyncio: provides asynchronous synchronization.

Application owns one shared StateManager instance and registers it through ServiceRegistry.

The State Manager implements the LifecycleComponent contract.

## 3. Lifecycle States

StateManager supports:

- CREATED
- RUNNING
- STOPPING
- STOPPED

A manager instance is single-use.

Startup is permitted only from CREATED.

The Event Bus must already be RUNNING before the State Manager starts.

State mutations are permitted only while the manager is RUNNING.

During shutdown:

1. The manager enters STOPPING.
2. New mutations are rejected.
3. Existing state-change notifications are allowed to finish.
4. The manager enters STOPPED.

Shutdown is idempotent after STOPPED.

A cancelled shutdown can be retried while the manager remains in STOPPING.

## 4. State Storage and Access

State is stored using non-empty string keys.

The public interface includes:

- get(key, default=None)
- snapshot()
- set(key, value, expected_version=None)
- update(values, expected_version=None)
- delete(key, expected_version=None)

### Reading State

get() returns a detached copy of the requested value.

If the key does not exist, the supplied default value is returned as a copy.

snapshot() returns a StateSnapshot containing:

- version
- values

The snapshot exposes a read-only top-level mapping.

Snapshot values are detached copies of the stored data. Modifying nested mutable objects in a snapshot does not modify the State Manager's internal state.

The snapshot is not guaranteed to be deeply immutable.

### Updating State

set() updates one key.

update() accepts a mapping and applies multiple changes as one logical transaction.

Input values are copied before they are stored.

All keys are validated before the update is applied.

The internal state is committed atomically under an asynchronous lock.

delete() removes an existing key and returns True when successful. It returns False when the key does not exist.

Values should be compatible with Python deepcopy operations.

## 5. State Versioning

The State Manager maintains an integer version.

The initial version is zero.

Every successful logical mutation that changes stored state increments the version exactly once.

Examples:

- Updating one key: one version increment.
- Updating several keys together: one version increment.
- Deleting an existing key: one version increment.
- Updating a key with an equal value: no increment.
- Deleting a nonexistent key: no increment.
- Applying an update that changes no values: no increment.

A StateSnapshot records the version at which the snapshot was created.

## 6. Optimistic Concurrency Control

State mutation methods optionally accept expected_version.

When supplied, the operation proceeds only when expected_version matches the current state version.

If the versions do not match, StateVersionConflictError is raised.

This prevents a caller from unknowingly overwriting state based on an outdated snapshot.

Example:

    snapshot = await state_manager.snapshot()

    await state_manager.set(
        "theme",
        "dark",
        expected_version=snapshot.version,
    )

If another operation changes the state before the update, the version check rejects the stale operation.

The version check and mutation occur under the same asynchronous lock.

## 7. State-Change Events

The State Manager publishes StateChanged events after successful mutations.

StateChanged extends the common Event contract.

It provides:

- Inherited event metadata.
- version
- changed_keys
- snapshot

The changed_keys field identifies the keys modified by the operation.

The snapshot contains the resulting state.

One logical update produces one StateChanged event.

No event is published when an operation produces no actual state change.

### Notification Execution

Notifications are published after releasing the State Manager's internal lock.

This allows event handlers to read and update application state without holding the original mutation lock.

Event handlers execute through EventBus.

If a notification handler fails, EventDispatchError is propagated after event dispatch completes.

The underlying state mutation remains committed even when notification delivery reports an error.

Notifications are in-process and are not persisted.

Concurrent state updates can publish notifications independently. Consumers must use the event version when determining which state version an event represents rather than assuming global notification ordering.

## 8. Concurrency and Synchronization

The State Manager uses asyncio.Lock to protect shared state operations.

The lock protects:

- State reads and writes.
- Version checks.
- Atomic updates.
- Snapshot creation.
- Notification tracking.

The state lock is released before event publication.

This prevents event handlers from holding up unrelated state operations while processing notifications.

The implementation is designed for asynchronous application tasks operating within the application's event loop. It does not provide a general cross-thread state-access interface.

## 9. Graceful Shutdown and Notification Safety

The State Manager tracks active state-change notifications.

Shutdown waits until active notifications finish.

New mutations are rejected after shutdown begins.

A notification handler cannot stop its own State Manager because shutdown would otherwise wait for the notification containing that handler.

ContextVar-based notification tracking also prevents child tasks created within notification handlers from initiating this re-entrant shutdown.

The Event Bus remains available until the State Manager has completed shutdown.

## 10. Application Integration

Application creates one shared StateManager instance using its shared EventBus.

The State Manager is registered as a built-in ServiceRegistry service and is exposed through:

    application.state_manager

It can also be resolved through:

    application.resolve_service(StateManager)

The built-in service registrations are:

- Settings
- logging.Logger
- EventBus
- StateManager

Lifecycle registration order:

    EventBus
        |
        v
    StateManager
        |
        v
    Application Components

Shutdown occurs in reverse order:

    Application Components
        |
        v
    StateManager
        |
        v
    EventBus

This guarantees that application components can use runtime state and publish events during their shutdown operations.

Startup rollback also cleans up the State Manager and Event Bus.

## 11. Exception Contracts

State-related exceptions include:

- StateManagerError
- StateManagerStateError
- InvalidStateKeyError
- StateVersionConflictError

They belong to the centralized application exception hierarchy.

Event dispatch failures use EventDispatchError from the Event Bus subsystem.

## 12. Current Boundaries

The current implementation provides centralized in-memory runtime state.

It does not provide:

- Persistent state storage.
- Database transactions.
- Cross-process state synchronization.
- Distributed locking.
- Persistent event delivery.
- Automatic conflict resolution.
- Deeply immutable snapshots.
- General-purpose cross-thread access.

Persistent state and session storage will be addressed by subsequent application-core and persistence milestones.

## 13. Testing

State management tests cover:

- Initial lifecycle state.
- Startup and mutation.
- State reads and writes.
- Atomic version increments.
- No-op updates.
- Defensive copying.
- Read-only detached snapshots.
- Optimistic concurrency.
- Concurrent version conflicts.
- State deletion.
- StateChanged event publication.
- Graceful shutdown.
- Active notification tracking.
- Re-entrant shutdown protection.

Application integration tests cover:

- Shared StateManager registration.
- Service resolution and singleton identity.
- Startup ordering.
- Shutdown ordering.
- State updates from application components.
- Startup rollback and cleanup.
