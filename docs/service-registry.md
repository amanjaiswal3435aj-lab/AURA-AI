# AURA AI — Configuration and Service Registry

## 1. Purpose

The configuration and service registration system provides centralized
access to application settings and manages dependencies between application
services.

It supports dependency injection, singleton service management, dependency
validation, and lifecycle integration.

## 2. Configuration Management

AURA uses Pydantic Settings as its configuration management foundation.

The Settings class provides:

- Validated application configuration.
- AURA_ environment-variable prefix.
- Optional .env file support.
- Application environment selection.
- Logging configuration.
- Persistent application data directory.
- Path normalization.

The get_settings() function provides a cached Settings instance.

Application registers two core services by default:

- Settings
- logging.Logger

These instances can be resolved by other services through the ServiceRegistry.

Configuration hot reload is not currently implemented.

## 3. Service Registry

ServiceRegistry manages service registration and resolution.

Supported operations:

- register_instance()
- register_factory()
- resolve()
- resolve_all()
- initialization_order()
- validate()

Service keys are Python classes or Protocol types.

## 4. Service Registration

### Existing instances

An existing object can be registered:

    registry.register_instance(Settings, settings)

### Factory registration

A service can be registered through a factory:

    registry.register_factory(
        DatabaseService,
        DatabaseService,
        dependencies=(Settings,),
    )

Factories receive dependencies as positional arguments in the
declared dependency order.

## 5. Dependency Injection

Dependencies are explicitly declared during registration.

Example:

    registry.register_instance(Settings, settings)

    registry.register_factory(
        DatabaseService,
        DatabaseService,
        dependencies=(Settings,),
    )

    registry.register_factory(
        UserRepository,
        UserRepository,
        dependencies=(DatabaseService,),
    )

The registry constructs dependencies before their dependants.

## 6. Initialization Order

The registry uses dependency-aware ordering.

If UserRepository depends on DatabaseService, and DatabaseService
depends on Settings, the initialization order is:

    Settings
       |
       v
    DatabaseService
       |
       v
    UserRepository

Registration order is preserved wherever dependency constraints
do not require another ordering.

## 7. Singleton Lifetime

The current registry implements singleton service lifetime.

Repeated resolution of the same service key returns the same instance.

Transient and scoped service lifetimes are not currently implemented.

Factories are synchronous in the current implementation.

## 8. Dependency Validation

The registry validates the dependency graph before resolve_all()
constructs services.

It detects:

- Missing dependencies.
- Circular dependencies.
- Duplicate registrations.
- Unregistered service resolution.
- Invalid service instances.
- Factory initialization failures.

Circular dependencies are reported with their dependency path.

Factory failures are wrapped in ServiceInitializationError while
preserving the original exception as the cause.

## 9. Registry Immutability

Registration is allowed before the first resolution attempt.

After resolution begins, new service registrations are rejected.

This prevents runtime changes to the dependency graph.

## 10. Thread Safety

ServiceRegistry uses a reentrant thread lock.

Concurrent resolution of the same service must result in one
singleton instance rather than multiple constructions.

## 11. Application Integration

Application provides:

- register_service_instance()
- register_service_factory()
- register_component_factory()
- register_component()
- resolve_service()

The application automatically registers Settings and logging.Logger.

During startup:

1. The complete service dependency graph is validated.
2. Registered services are resolved.
3. Factory-created lifecycle components are registered.
4. LifecycleManager initializes the components.

Factory-created lifecycle components are initialized in dependency order.

Shutdown is handled by LifecycleManager in reverse component order.

Ordinary services do not automatically participate in lifecycle
management. Services requiring startup and shutdown operations must
be registered through register_component_factory().

## 12. Error Handling

Service registry exceptions include:

- ServiceRegistryError
- DuplicateServiceRegistrationError
- ServiceNotRegisteredError
- MissingServiceDependencyError
- CircularServiceDependencyError
- ServiceInitializationError

These exceptions are part of the application-level AuraError hierarchy.

## 13. Current Limitations

The current implementation does not provide:

- Configuration hot reload.
- Transient service lifetime.
- Request-scoped service lifetime.
- Asynchronous service factories.
- Dynamic registration after resolution begins.
- Automatic lifecycle management for ordinary services.

These capabilities can be evaluated in later development stages.

## 14. Testing

The registry is tested for:

- Instance and factory registration.
- Singleton identity.
- Dependency injection.
- Initialization ordering.
- Missing dependencies.
- Circular dependencies.
- Duplicate registrations.
- Factory failures.
- Read-only resolution results.
- Concurrent resolution.
- Registry immutability.

Application integration tests additionally verify service resolution
and lifecycle component initialization.
