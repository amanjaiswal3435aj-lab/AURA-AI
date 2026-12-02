# AURA AI — Session Management

## 1. Purpose

SessionManager provides centralized management of independent application interaction sessions.

A session represents one logical interaction context within AURA AI.

The Session Manager is responsible for:

- Session creation and unique identification.
- Session lookup and validation.
- Active-session tracking.
- Session metadata management.
- Session versioning.
- Optimistic concurrency control.
- Session lifecycle management.
- Session isolation.
- Session lifecycle event publication.
- Graceful session closure during application shutdown.

The implementation uses in-memory storage. It does not provide persistent session storage or conversation history.

## 2. Architectural Position

SessionManager is a core application service.

Its primary dependency is the shared EventBus.

Application owns one SessionManager instance and registers it through ServiceRegistry.

The Session Manager implements the LifecycleComponent contract.

SessionManager is separate from StateManager:

- StateManager manages application-wide runtime state.
- SessionManager manages independent interaction sessions.
- EventBus provides internal event communication.
- TaskManager will manage background and application tasks in a later milestone.

Session metadata is not stored in the application-wide StateManager.

## 3. Session Data Model

The Session dataclass represents an immutable session snapshot.

Its attributes are:

- session_id: UUID
- status: SessionStatus
- created_at: datetime
- last_activity_at: datetime
- closed_at: datetime | None
- version: int
- metadata: Mapping[str, object]

Session identifiers are generated using UUID4.

Session timestamps must be timezone-aware.

The initial session version is zero.

### Session Lifecycle

SessionStatus supports:

- ACTIVE
- CLOSED

A session can transition from ACTIVE to CLOSED exactly once.

Closed sessions cannot be reopened.

A closed snapshot records the closure timestamp and increments the session version.

## 4. Metadata Management and Isolation

Session metadata is supplied as a mapping with non-empty string keys.

Metadata values are defensively copied using deepcopy.

The public Session model is a frozen dataclass. Its metadata mapping is read-only at the top level.

Nested mutable metadata values are detached copies, not deeply immutable objects.

The Session Manager never returns its internal Session records directly.

Every lookup and listing operation returns detached Session snapshots.

### Metadata Updates

update_metadata() merges supplied keys into existing metadata.

The merge is shallow at the top-level key.

For example, updating:

    {"language": "hi", "voice": True}

does not remove unrelated existing metadata keys.

A successful logical update:

1. Validates the metadata.
2. Checks the expected version when supplied.
3. Identifies changed keys.
4. Creates a new Session snapshot.
5. Increments the session version exactly once.
6. Updates last_activity_at.
7. Publishes SessionMetadataUpdated.

No-op updates do not increment the version or publish an event.

## 5. Optimistic Concurrency

Session metadata updates optionally accept expected_version.

The operation proceeds only when the supplied version matches the current session version.

A mismatch raises SessionVersionConflictError.

The version check and metadata update occur under the same asynchronous lock.

This prevents concurrent operations from silently overwriting changes based on outdated session snapshots.

## 6. Session Manager Interface

The public asynchronous interface includes:

- create_session(metadata=None)
- get_session(session_id)
- list_active_sessions()
- update_metadata(session_id, metadata, expected_version=None)
- close_session(session_id)
- start()
- stop()

The manager also exposes:

- status
- active_session_count
- closed_session_count
- active_notifications

### Creation

create_session() generates a unique UUID4 identifier, initializes an ACTIVE session, stores it, and publishes SessionCreated.

The returned Session is a detached snapshot.

### Lookup

get_session() retrieves an active session by UUID.

An unknown or previously closed identifier raises SessionNotFoundError.

list_active_sessions() returns detached snapshots in creation order.

### Closure

close_session() closes an active session and publishes SessionClosed.

It returns:

- True when a session is successfully closed.
- False when the identifier belongs to a session already closed.

An unknown identifier raises SessionNotFoundError.

Closed identifiers are retained in memory for the lifetime of the manager so repeated closure can be distinguished from lookup of an unknown session.

## 7. Session Events

The Session Manager publishes three typed events:

### SessionCreated

Published after a session has been created and registered.

Contains:

- session

### SessionMetadataUpdated

Published after successful metadata modification.

Contains:

- session
- changed_keys

### SessionClosed

Published after a session is closed.

Contains:

- session

All session events inherit the common Event contract and therefore include:

- event_id
- occurred_at
- correlation_id
- causation_id

Events are published after releasing the internal session lock.

Notifications are in-process and are not persisted.

If event handlers fail during an ordinary session operation, EventDispatchError is propagated. The underlying session mutation remains committed.

## 8. Lifecycle and Shutdown

SessionManager supports:

- CREATED
- RUNNING
- STOPPING
- STOPPED

The EventBus must be RUNNING before the Session Manager starts.

Session creation, metadata updates, and closure are permitted only while the manager is RUNNING.

Read operations remain available while the manager is STOPPING and existing notifications are draining.

During shutdown:

1. The manager enters STOPPING.
2. New mutations are rejected.
3. Existing notifications are allowed to finish.
4. Remaining active sessions are converted into CLOSED snapshots.
5. Active sessions are removed from the registry.
6. SessionClosed notifications are attempted for every remaining session.
7. The manager enters STOPPED.

Shutdown is idempotent after STOPPED.

If shutdown is cancelled while waiting for active notifications, the manager remains in STOPPING and shutdown can be retried.

If cancellation occurs during closure notification dispatch, all remaining closure notification attempts are made before cancellation is propagated.

Notification failures during shutdown are collected and reported through SessionShutdownError.

Sessions remain closed even when notification delivery fails. Notification delivery is best-effort and is not automatically retried.

## 9. Concurrency and Synchronization

The Session Manager uses asyncio.Lock to protect session storage, lifecycle checks, metadata updates, and version validation.

A separate asynchronous shutdown lock serializes concurrent shutdown attempts.

Notification tracking ensures shutdown does not race with already-started session operations.

Event handlers execute after the session lock is released.

ContextVar-based notification tracking prevents notification handlers and their child tasks from stopping their own Session Manager.

The implementation is designed for asynchronous application tasks within the application's event loop. It does not provide general-purpose cross-thread access.

## 10. Application Integration

Application owns one shared SessionManager instance.

It is registered through ServiceRegistry and exposed through:

    application.session_manager

It can also be resolved using:

    application.resolve_service(SessionManager)

The five built-in core services are:

- Settings
- logging.Logger
- EventBus
- StateManager
- SessionManager

Lifecycle registration order:

    EventBus
        |
        v
    StateManager
        |
        v
    SessionManager
        |
        v
    Application Components

Shutdown reverses this order.

Application components can use sessions during their shutdown operations.

The Session Manager closes remaining sessions before StateManager and EventBus stop.

Startup rollback also shuts down the Session Manager.

## 11. Exception Contracts

Session-related exceptions include:

- SessionManagerError
- SessionManagerStateError
- SessionNotFoundError
- InvalidSessionMetadataError
- SessionVersionConflictError
- SessionShutdownError

They belong to the centralized application exception hierarchy.

Event dispatch failures use EventDispatchError from the Event Bus subsystem.

## 12. Current Boundaries

The current implementation provides in-memory session management.

It does not provide:

- Persistent session storage.
- Session restoration after application restart.
- Conversation message history.
- User authentication.
- Multi-user authorization.
- Automatic session expiration.
- Cross-process session synchronization.
- Distributed session storage.
- Automatic notification retries.

These capabilities require separate architectural decisions in later milestones.

## 13. Testing

Session contract tests cover:

- Initial session values.
- Metadata validation.
- Defensive copying.
- Read-only metadata mappings.
- Dataclass immutability.
- Timestamp validation.
- Session lifecycle invariants.
- Version validation.
- Typed event contracts.

Session Manager tests cover:

- Initial lifecycle state.
- EventBus dependency.
- Session creation and unique identifiers.
- SessionCreated publication.
- Session lookup.
- Unknown session handling.
- Active-session listing.
- Metadata isolation.
- Metadata updates and version increments.
- No-op updates.
- Optimistic concurrency.
- Concurrent version conflicts.
- Session closure.
- Repeated closure.
- Closed-session lookup and mutation rejection.
- Graceful shutdown.
- Notification tracking.
- Re-entrant shutdown protection.
- Notification failure handling.
- Cancellation and shutdown retry.
- Mutation rejection during shutdown.

Application integration tests cover:

- Singleton service registration.
- SessionManager dependency resolution.
- Startup ordering.
- Shutdown ordering.
- Session availability during component shutdown.
- Automatic session closure.
- Startup rollback.
