# AURA AI — Architecture Decisions (Initial Baseline)

## Product objective

AURA is a Windows 11 personal AI desktop assistant. It will understand user requests, plan work, and perform only operations exposed through tested, permission-controlled interfaces.

## Initial architecture

```text
PySide6 Desktop UI (planned)
        |
Application Core
        |
Conversation / Agent Orchestration (planned)
        |
Policy and Approval Engine  <---- deterministic; outside the LLM
        |
Registered Tool Interfaces
        |
Execution, Verification, and Audit

Supporting services:
- Provider adapters: local Ollama and optional cloud providers
- Configuration and logging
- SQLite persistence, introduced with the database milestone
- Knowledge, memory, voice, scheduling, and integrations in later phases
```

## Decisions

1. **Runtime:** official, Authenticode-signed CPython 3.14.10 on this Windows machine. The unsigned uv-managed interpreter was blocked by Windows Application Control, so it is not the project runtime.
2. **Dependency management:** uv with a committed `uv.lock`; project dependencies are declared in `pyproject.toml`.
3. **Layout:** `src/aura` package layout, with tests outside the application package.
4. **Configuration:** Pydantic Settings with the `AURA_` environment-variable prefix. `.env` is optional, ignored by Git, and must not contain secrets.
5. **Persistent data:** `%LOCALAPPDATA%\AURA AI`, outside the repository. Logs are stored under `logs` and are rotated.
6. **AI providers:** provider-independent adapters. Ollama is optional; cloud providers are optional. No model is loaded automatically at startup.
7. **Trust boundary:** model output is untrusted. It cannot grant permissions, approve its own plan, or bypass deterministic policy checks.
8. **Computer operations:** only registered tools with validated schemas and explicit policy checks may perform actions. No unrestricted shell tool and no arbitrary generated-code execution.
9. **High-impact operations:** preview and explicit user approval are required before irreversible or sensitive actions.
10. **Incremental dependencies:** install a library when its phase uses it. PySide6, SQLAlchemy/Alembic, HTTPX/provider SDKs, voice packages, and PyInstaller were compatibility-smoke-tested in a temporary environment but are not all included in the initial project environment.

## Hardware constraints

Development machine: Intel Core i5-13420H, 16 GB RAM, Intel UHD integrated graphics. A Qwen 2.5 3B Q4_K_M benchmark ran on CPU at approximately 9.34–11.67 generated tokens/second in two short tests. The tests reduced available memory by roughly 1.9 GB. Local inference must therefore be opt-in, resource-aware, and unloadable; GPU acceleration must not be assumed.

## Deferred decisions

- Exact desktop UI structure and Qt threading model: before the UI milestone.
- Database schema and SQLite concurrency strategy: before persistence implementation.
- Provider/model routing policy: before AI provider implementation.
- Voice model selection: after separate compatibility and resource testing.
- Installer and signing strategy: before packaging and deployment.

## Phase 2 — Configuration and Service Architecture

### Configuration

The existing Pydantic Settings implementation remains the central
configuration source.

Settings and the application logger are registered as core services.

### Dependency Injection

ServiceRegistry provides:

- Type-based service registration.
- Existing-instance registration.
- Factory-based registration.
- Explicit dependency declarations.
- Dependency graph validation.
- Singleton instance resolution.
- Thread-safe resolution.

### Lifecycle Integration

Application coordinates ServiceRegistry and LifecycleManager.

Startup sequence:

1. Validate service dependencies.
2. Resolve registered services.
3. Register factory-created lifecycle components.
4. Initialize lifecycle components.

Shutdown uses reverse component initialization order.

### Architectural Boundaries

Ordinary services and lifecycle-managed components are distinct.

Services requiring startup and shutdown operations must explicitly
implement the LifecycleComponent contract.

Service registration becomes immutable after the first resolution attempt.

## Phase 2 — Event Bus and Internal Messaging

AURA uses a shared asynchronous EventBus instance registered
through ServiceRegistry and managed by LifecycleManager.

The Event Bus provides typed subscriptions, sequential handler
execution, inherited event subscriptions, failure aggregation,
and graceful shutdown.

The Event Bus starts before other lifecycle components and stops
after them.

Internal messaging contracts use generic immutable MessageEnvelope
objects with message IDs, UTC timestamps, optional correlation IDs,
causation IDs, and sender metadata.

The current implementation provides in-process communication.
Distributed messaging and persistent event delivery remain outside
this milestone.

## Phase 2 — Application State Management

Application runtime state is managed by a dedicated StateManager.

The State Manager is distinct from Pydantic Settings:

- Settings provides application configuration.
- StateManager provides mutable runtime application state.
- ServiceRegistry provides dependency registration and resolution.
- LifecycleManager coordinates component startup and shutdown.

### State Management Capabilities

StateManager provides:

- Centralized key-based state storage.
- Controlled asynchronous reads and writes.
- Atomic multi-key updates.
- Defensive copying of state values.
- Versioned state snapshots.
- Optimistic concurrency through expected_version.
- State deletion.
- Typed StateChanged event publication.
- Graceful notification-aware shutdown.

### Concurrency

An asynchronous lock protects state mutations, version checks, snapshots, and notification tracking.

The lock is released before event handlers execute.

This prevents event handlers from blocking the state manager's internal critical section.

State-change notifications contain the resulting state version and a detached snapshot.

Concurrent publications are independent; consumers should inspect event versions rather than assume global notification ordering.

### Trust and Persistence Boundaries

Runtime state is stored in memory.

It is not a persistent database, conversation history, or long-term memory implementation.

State values are copied on input and output. Snapshots expose a read-only top-level mapping, but nested mutable values are not deeply immutable.

The State Manager does not make AI-generated values trusted or grant permissions.

Future policy and approval decisions must remain under deterministic application-controlled mechanisms.

### Lifecycle Integration

Application owns one shared StateManager instance.

It is registered through ServiceRegistry and exposed through:

    application.state_manager

It can also be resolved through:

    application.resolve_service(StateManager)

The core lifecycle registration order is:

1. EventBus
2. StateManager
3. Other application components

Shutdown reverses this order.

Consequently, application components can publish events and access runtime state during their shutdown operations.

The State Manager completes notification cleanup before the Event Bus shuts down.

## Phase 2 — Session Management

AURA uses a dedicated SessionManager to manage independent interaction sessions.

SessionManager is distinct from StateManager:

- StateManager manages shared application-wide runtime state.
- SessionManager manages independent interaction contexts.
- EventBus handles session lifecycle notifications.

### Session Model

Each session has:

- A UUID4 identifier.
- An ACTIVE or CLOSED lifecycle status.
- Creation and last-activity timestamps.
- An optional closure timestamp.
- A monotonically increasing session version.
- Independent metadata.

Session metadata is defensively copied and exposed through detached session snapshots.

### Concurrency and Isolation

Session metadata updates are atomic.

Optimistic concurrency uses expected_version to reject stale updates.

The session manager protects internal storage using asynchronous synchronization.

Session notifications are published after releasing the internal lock.

### Session Events

The EventBus receives:

- SessionCreated
- SessionMetadataUpdated
- SessionClosed

Session changes are represented through immutable event contracts and detached session snapshots.

### Lifecycle Integration

Application owns one shared SessionManager.

It is registered through ServiceRegistry and exposed through:

    application.session_manager

The core lifecycle registration order is:

1. EventBus
2. StateManager
3. SessionManager
4. Other application components

Shutdown reverses this order.

The Session Manager closes remaining active sessions and attempts their closure notifications before StateManager and EventBus stop.

### Persistence and Trust Boundaries

The current session implementation is in-memory.

It does not provide authentication, multi-user authorization, persistent session restoration, or conversation history.

Session metadata does not grant permissions or make AI-generated content trusted.

Deterministic application policy and approval mechanisms remain outside the session subsystem.
## Phase 2 — Task Management

Application owns one shared TaskManager, registered as a lifecycle-managed service.
TaskManager depends on the shared EventBus and SessionManager. It starts after
SessionManager and stops before it, so task lifecycle notifications and
session-closure coordination remain available throughout task shutdown.

### Task model and lifecycle

Tasks use immutable snapshots with UUID identifiers, a name, optional session
ownership, UTC lifecycle timestamps, a monotonically increasing version, and
one of five states: PENDING, RUNNING, COMPLETED, FAILED, or CANCELLED.
Valid transitions are PENDING to RUNNING or CANCELLED, and RUNNING to
COMPLETED, FAILED, or CANCELLED. Terminal states do not transition again.

### Admission and execution

TaskManager accepts application-defined, zero-argument asynchronous callables.
It bounds concurrent execution and pending admission. The default capacity is
two concurrent operations and fifty pending tasks; both limits are configurable.
Accepted operations execute in the background. Results, original operation
exceptions, and notification failures are retained separately in memory.

### Events and failure isolation

TaskSubmitted, TaskStarted, TaskCompleted, TaskFailed, and TaskCancelled are
published through EventBus. Committed task state is authoritative even when
an event subscriber fails. Notification failures do not rewrite task outcomes.

### Session ownership

A session-scoped task must reference an active session when submitted. When a
session closes, only non-terminal tasks owned by that session are cancelled.
Unscoped tasks and tasks associated with other sessions remain independent.

### Cancellation and shutdown

Individual tasks can be cancelled. Shutdown supports DRAIN, CANCEL_PENDING,
and CANCEL_ALL policies. New submissions are rejected after shutdown begins,
and shutdown coordinates accepted operations, cancellation cleanup, and task
lifecycle notifications before the manager reaches STOPPED.

### Trust and persistence boundaries

TaskManager is not an unrestricted command executor. It does not interpret
shell commands, arbitrary source strings, or LLM-generated instructions as
executable work. Deterministic permission checks and approval decisions remain
outside the task engine. Task records, results, exceptions, and closed-session
identifiers are in-memory; persistence and process recovery are deferred.

## Stabilization Hardening Addendum (Phases 1--7)

As of 2026-12-07, Phases 1 through 7 are implemented and stabilized across 84 application modules, 15 wired services, and 30 registered built-in tools. Key enforced boundaries include fail-closed reparse-point inspection (`path_security.py`), mandatory `invocation_id` + SHA-256 `arguments_digest` approval binding, fail-closed two-stage `INTENT -> OUTCOME` auditing (with explicit `audit_persisted` truthfulness rather than guaranteed-persistence claims), detached worker output validation and coordinated shutdown draining before SQLite close, single monotonic AI deadlines, stale-model unavailability tracking, and disabled Phase 11 voice controls.
