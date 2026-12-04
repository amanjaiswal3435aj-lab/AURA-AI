"""Tests for dependency-aware service registration and resolution."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from time import sleep

import pytest

from aura.core.exceptions import (
    CircularServiceDependencyError,
    DuplicateServiceRegistrationError,
    MissingServiceDependencyError,
    ServiceInitializationError,
    ServiceNotRegisteredError,
    ServiceRegistryError,
)
from aura.core.service_registry import ServiceRegistry


class Settings:
    """Test configuration service."""

    def __init__(self, value: str = "testing") -> None:
        self.value = value


class Database:
    """Test database service."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings


class Repository:
    """Test repository service."""

    def __init__(self, database: Database) -> None:
        self.database = database


class Logger:
    """Test logger service."""


def test_empty_registry_has_no_registered_services() -> None:
    registry = ServiceRegistry()

    assert registry.registered_keys == ()
    assert registry.resolved_keys == ()
    assert registry.initialization_order() == ()


def test_register_and_resolve_existing_instance() -> None:
    registry = ServiceRegistry()
    settings = Settings()

    registry.register_instance(Settings, settings)

    assert registry.resolve(Settings) is settings
    assert registry.resolve(Settings) is settings
    assert registry.resolved_keys == (Settings,)


def test_register_instance_rejects_incompatible_type() -> None:
    registry = ServiceRegistry()

    with pytest.raises(ServiceRegistryError):
        registry.register_instance(Settings, Logger())


def test_register_instance_rejects_none() -> None:
    registry = ServiceRegistry()

    with pytest.raises(ServiceRegistryError):
        registry.register_instance(Settings, None)  # type: ignore[arg-type]


def test_register_factory_and_resolve_service() -> None:
    registry = ServiceRegistry()
    constructions = 0

    def create_settings() -> Settings:
        nonlocal constructions
        constructions += 1
        return Settings()

    registry.register_factory(Settings, create_settings)

    first = registry.resolve(Settings)
    second = registry.resolve(Settings)

    assert isinstance(first, Settings)
    assert first is second
    assert constructions == 1


def test_factory_receives_declared_dependencies() -> None:
    registry = ServiceRegistry()

    settings = Settings("production")
    registry.register_instance(Settings, settings)

    registry.register_factory(
        Database,
        Database,
        dependencies=(Settings,),
    )

    registry.register_factory(
        Repository,
        Repository,
        dependencies=(Database,),
    )

    repository = registry.resolve(Repository)

    assert isinstance(repository, Repository)
    assert repository.database.settings is settings


def test_dependencies_are_initialized_before_dependants() -> None:
    registry = ServiceRegistry()

    registry.register_factory(
        Repository,
        Repository,
        dependencies=(Database,),
    )

    registry.register_factory(
        Database,
        Database,
        dependencies=(Settings,),
    )

    registry.register_factory(Settings, Settings)

    order = registry.initialization_order()

    assert order.index(Settings) < order.index(Database)
    assert order.index(Database) < order.index(Repository)


def test_resolving_service_constructs_dependencies_first() -> None:
    registry = ServiceRegistry()
    events: list[str] = []

    class ConfigService:
        pass

    class DatabaseService:
        def __init__(self, config: ConfigService) -> None:
            self.config = config

    class RepositoryService:
        def __init__(self, database: DatabaseService) -> None:
            self.database = database

    def create_config() -> ConfigService:
        events.append("config")
        return ConfigService()

    def create_database(config: ConfigService) -> DatabaseService:
        events.append("database")
        return DatabaseService(config)

    def create_repository(database: DatabaseService) -> RepositoryService:
        events.append("repository")
        return RepositoryService(database)

    registry.register_factory(
        RepositoryService,
        create_repository,
        dependencies=(DatabaseService,),
    )
    registry.register_factory(
        DatabaseService,
        create_database,
        dependencies=(ConfigService,),
    )
    registry.register_factory(ConfigService, create_config)

    repository = registry.resolve(RepositoryService)

    assert isinstance(repository, RepositoryService)
    assert events == ["config", "database", "repository"]


def test_missing_dependency_is_detected_during_validation() -> None:
    registry = ServiceRegistry()

    registry.register_factory(
        Database,
        Database,
        dependencies=(Settings,),
    )

    with pytest.raises(MissingServiceDependencyError) as captured:
        registry.validate()

    assert captured.value.service_key is Database
    assert captured.value.dependency_key is Settings


def test_missing_dependency_is_detected_during_resolution() -> None:
    registry = ServiceRegistry()

    registry.register_factory(
        Database,
        Database,
        dependencies=(Settings,),
    )

    with pytest.raises(MissingServiceDependencyError):
        registry.resolve(Database)


def test_resolving_unregistered_service_is_rejected() -> None:
    registry = ServiceRegistry()

    with pytest.raises(ServiceNotRegisteredError) as captured:
        registry.resolve(Settings)

    assert captured.value.service_key is Settings


def test_duplicate_registration_is_rejected() -> None:
    registry = ServiceRegistry()

    registry.register_instance(Settings, Settings())

    with pytest.raises(DuplicateServiceRegistrationError):
        registry.register_instance(Settings, Settings())


def test_duplicate_factory_registration_is_rejected() -> None:
    registry = ServiceRegistry()

    registry.register_factory(Settings, Settings)

    with pytest.raises(DuplicateServiceRegistrationError):
        registry.register_factory(Settings, Settings)


def test_registration_is_rejected_after_resolution() -> None:
    registry = ServiceRegistry()

    registry.register_factory(Settings, Settings)
    registry.resolve(Settings)

    with pytest.raises(ServiceRegistryError):
        registry.register_factory(Logger, Logger)


def test_circular_dependency_is_detected_during_validation() -> None:
    registry = ServiceRegistry()

    registry.register_factory(
        Database,
        Database,
        dependencies=(Repository,),
    )

    registry.register_factory(
        Repository,
        Repository,
        dependencies=(Database,),
    )

    with pytest.raises(CircularServiceDependencyError) as captured:
        registry.validate()

    assert captured.value.dependency_path == (
        Database,
        Repository,
        Database,
    )


def test_circular_dependency_is_detected_during_resolution() -> None:
    registry = ServiceRegistry()

    registry.register_factory(
        Database,
        Database,
        dependencies=(Repository,),
    )

    registry.register_factory(
        Repository,
        Repository,
        dependencies=(Database,),
    )

    with pytest.raises(CircularServiceDependencyError):
        registry.resolve(Database)


def test_factory_failure_preserves_original_exception() -> None:
    registry = ServiceRegistry()

    def failing_factory() -> Settings:
        raise RuntimeError("Simulated settings construction failure")

    registry.register_factory(Settings, failing_factory)

    with pytest.raises(ServiceInitializationError) as captured:
        registry.resolve(Settings)

    assert captured.value.service_key is Settings
    assert isinstance(captured.value.cause, RuntimeError)
    assert isinstance(captured.value.__cause__, RuntimeError)


def test_factory_returning_none_is_rejected() -> None:
    registry = ServiceRegistry()

    registry.register_factory(
        Settings,
        lambda: None,  # type: ignore[arg-type]
    )

    with pytest.raises(ServiceInitializationError):
        registry.resolve(Settings)


def test_factory_returning_incompatible_type_is_rejected() -> None:
    registry = ServiceRegistry()

    registry.register_factory(
        Settings,
        Logger,  # type: ignore[arg-type]
    )

    with pytest.raises(ServiceInitializationError):
        registry.resolve(Settings)


def test_resolve_all_constructs_every_registered_service() -> None:
    registry = ServiceRegistry()

    registry.register_factory(Settings, Settings)
    registry.register_factory(
        Database,
        Database,
        dependencies=(Settings,),
    )

    instances = registry.resolve_all()

    assert Settings in instances
    assert Database in instances
    assert isinstance(instances[Settings], Settings)
    assert isinstance(instances[Database], Database)

    assert registry.resolved_keys == (Settings, Database)


def test_resolve_all_returns_read_only_mapping() -> None:
    registry = ServiceRegistry()
    registry.register_factory(Settings, Settings)

    instances = registry.resolve_all()

    with pytest.raises(TypeError):
        instances[Logger] = Logger()  # type: ignore[index]


def test_resolve_all_validates_graph_before_factory_execution() -> None:
    registry = ServiceRegistry()
    constructions = 0

    def create_settings() -> Settings:
        nonlocal constructions
        constructions += 1
        return Settings()

    registry.register_factory(Settings, create_settings)
    registry.register_factory(
        Database,
        Database,
        dependencies=(Repository,),
    )
    registry.register_factory(
        Repository,
        Repository,
        dependencies=(Database,),
    )

    with pytest.raises(CircularServiceDependencyError):
        registry.resolve_all()

    assert constructions == 0


def test_concurrent_resolution_constructs_singleton_once() -> None:
    registry = ServiceRegistry()

    construction_count = 0
    counter_lock = Lock()
    start_barrier = Barrier(8)

    def create_settings() -> Settings:
        nonlocal construction_count

        with counter_lock:
            construction_count += 1

        sleep(0.02)

        return Settings()

    registry.register_factory(Settings, create_settings)

    def resolve_simultaneously() -> Settings:
        start_barrier.wait()
        return registry.resolve(Settings)

    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(resolve_simultaneously) for _ in range(8)]

        instances = [future.result() for future in futures]

    assert construction_count == 1
    assert all(instance is instances[0] for instance in instances)


def test_failed_resolution_does_not_allow_late_registration() -> None:
    registry = ServiceRegistry()

    with pytest.raises(ServiceNotRegisteredError):
        registry.resolve(Settings)

    with pytest.raises(ServiceRegistryError):
        registry.register_factory(Settings, Settings)


def test_registered_keys_preserve_registration_order() -> None:
    registry = ServiceRegistry()

    registry.register_factory(Settings, Settings)
    registry.register_factory(Database, Database)

    assert registry.registered_keys == (Settings, Database)
