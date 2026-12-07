# AURA AI — Application Lifecycle

## 1. Purpose

The application lifecycle system manages initialization, execution readiness,
and resource cleanup for AURA AI components.

It provides a common lifecycle contract so that future services can be
initialized and shut down in a predictable order.

## 2. Lifecycle States

LifecycleManager supports:

- CREATED
- STARTING
- RUNNING
- STOPPING
- STOPPED
- FAILED

A manager instance is single-use.

Registration is permitted only in CREATED.
Startup is permitted only in CREATED.
Shutdown is permitted in RUNNING or FAILED.
Shutdown from CREATED transitions directly to STOPPED.
Repeated shutdown after STOPPED is harmless.

## 3. Component Contract

Every lifecycle component must provide:

- A unique, non-empty string name.
- An asynchronous start() method.
- An asynchronous stop() method.

Conceptually:

    class LifecycleComponent(Protocol):
        name: str

        async def start(self) -> None:
            ...

        async def stop(self) -> None:
            ...

Components do not need to inherit from a shared implementation class.
They only need to satisfy the protocol.

## 4. Registration and Initialization

Components are registered before startup.

Registration order determines initialization order.

Example:

    Configuration
        |
        v
    Database
        |
        v
    Event Bus
        |
        v
    Task Manager

The component that fails during startup is also included in rollback because
it may have allocated resources before raising an exception.

## 5. Shutdown and Rollback

Components are shut down in reverse registration order.

Example:

    Task Manager
        |
        v
    Event Bus
        |
        v
    Database
        |
        v
    Configuration

If startup fails, the lifecycle manager attempts cleanup of all components
whose startup was attempted.

If shutdown of one component fails, cleanup continues for the remaining
components.

Failed cleanup operations are retained for a subsequent shutdown retry.

## 6. Cancellation

Lifecycle operations are asynchronous.

Cancellation during component startup triggers rollback.

Cancellation during component shutdown does not intentionally prevent
remaining cleanup attempts.

Cancellation is propagated after cleanup attempts, and incomplete cleanup
is retained for retry.

## 7. Concurrency

Startup and shutdown operations are serialized using an asynchronous lock.

This prevents concurrent lifecycle operations from modifying the same
manager simultaneously.

## 8. Application Integration

Application owns a LifecycleManager and exposes:

- register_component(component)
- start()
- shutdown()
- state

The command-line main() function remains synchronous and uses asyncio.run()
to execute the asynchronous application lifecycle.

At this development stage, the command-line bootstrap performs a startup
and shutdown verification run. A persistent runtime loop will be introduced
when the desktop application host is developed.

## 9. Error Handling

Lifecycle failures use the application exception hierarchy:

- AuraError
- LifecycleError
- ComponentRegistrationError
- InvalidLifecycleTransitionError
- LifecycleStartupError
- LifecycleShutdownError

Startup and shutdown failures are reported through the application logger.

The original component failure and cleanup failure details are retained
where applicable.

## 10. Testing

The lifecycle implementation is covered by tests for:

- Component registration and validation.
- Initialization order.
- Reverse shutdown order.
- Startup failure and rollback.
- Shutdown failure and continued cleanup.
- Cleanup retry.
- Invalid state transitions.
- Cancellation handling.
- Application bootstrap integration.

## Coordinated Shutdown & Worker Draining

`LifecycleManager.shutdown()` stops components in strict reverse order: `TaskManager` -> `AgentEngine` (which calls `ToolExecutor.shutdown(grace_seconds=5.0)` to refuse new calls and drain detached worker reconciliations) -> `ConversationEngine` -> `AIProviderManager` -> `DatabaseManager` -> `SessionManager` -> `StateManager` -> `EventBus`. `run_desktop_app()` inspects `AsyncBackendBridge.stop()` and returns non-zero if shutdown is incomplete.
