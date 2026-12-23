"""Tests for application bootstrap and lifecycle integration."""

import logging
from dataclasses import dataclass
from pathlib import Path

import pytest

from aura.core.application import Application, _run_application, main
from aura.core.config import Settings
from aura.core.event_bus import EventBus, EventBusState
from aura.core.events import Event
from aura.core.lifecycle import LifecycleState
from aura.core.session import SessionClosed, SessionCreated
from aura.core.session_manager import SessionManager, SessionManagerStatus
from aura.core.state import StateChanged, StateManager, StateManagerStatus
from aura.core.task_manager import TaskStatus


@dataclass(frozen=True, slots=True)
class ApplicationTestEvent(Event):
    message: str


class RecordingComponent:
    """Component used to verify application lifecycle integration."""

    def __init__(self, name: str, events: list[str]) -> None:
        self.name = name
        self.events = events

    async def start(self) -> None:
        self.events.append(f"{self.name}.start")

    async def stop(self) -> None:
        self.events.append(f"{self.name}.stop")


def test_main_initializes_application_and_log_file(
    monkeypatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("AURA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AURA_ENVIRONMENT", "testing")

    exit_code = main()

    assert exit_code == 0

    log_file = tmp_path / "logs" / "aura.log"

    assert log_file.is_file()

    log_content = log_file.read_text(encoding="utf-8")

    assert "Starting AURA AI" in log_content
    assert "Application lifecycle entered RUNNING state." in log_content
    assert "Application lifecycle entered STOPPED state." in log_content
    assert "Application lifecycle completed." in log_content


@pytest.mark.asyncio
async def test_application_starts_and_stops_registered_components(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.application")

    application = Application(settings, logger)
    events: list[str] = []

    application.register_component(RecordingComponent("configuration", events))
    application.register_component(RecordingComponent("database", events))

    await application.start()

    assert application.state is LifecycleState.RUNNING

    assert events == [
        "configuration.start",
        "database.start",
    ]

    await application.shutdown()

    assert application.state is LifecycleState.STOPPED

    assert events == [
        "configuration.start",
        "database.start",
        "database.stop",
        "configuration.stop",
    ]


def test_main_returns_failure_when_settings_initialization_fails(
    monkeypatch,
    caplog,
) -> None:
    def fail_settings() -> Settings:
        raise RuntimeError("Simulated configuration failure")

    monkeypatch.setattr(
        "aura.core.application.get_settings",
        fail_settings,
    )

    with caplog.at_level(logging.ERROR):
        exit_code = main()

    assert exit_code == 1
    assert "AURA startup failed" in caplog.text
    assert "Simulated configuration failure" in caplog.text


def test_main_returns_failure_when_logging_initialization_fails(
    monkeypatch,
    tmp_path: Path,
    caplog,
) -> None:
    blocked_data_dir = tmp_path / "data-dir-file"

    blocked_data_dir.write_text(
        "This file prevents directory creation.",
        encoding="utf-8",
    )

    settings = Settings(
        _env_file=None,
        data_dir=blocked_data_dir,
    )

    monkeypatch.setattr(
        "aura.core.application.get_settings",
        lambda: settings,
    )

    with caplog.at_level(logging.ERROR):
        exit_code = main()

    assert exit_code == 1
    assert "AURA startup failed" in caplog.text

    assert any(record.exc_info is not None for record in caplog.records)


@pytest.mark.asyncio
async def test_application_bootstrap_retries_failed_startup_cleanup(
    tmp_path: Path,
    caplog,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.startup_failure")
    application = Application(settings, logger)

    events: list[str] = []

    class FailingComponent:
        name = "database"

        def __init__(self) -> None:
            self.stop_attempts = 0

        async def start(self) -> None:
            events.append("database.start")
            raise RuntimeError("Simulated database startup failure")

        async def stop(self) -> None:
            self.stop_attempts += 1
            events.append("database.stop")

            if self.stop_attempts == 1:
                raise RuntimeError("Temporary database cleanup failure")

    database = FailingComponent()

    application.register_component(RecordingComponent("configuration", events))
    application.register_component(database)

    with caplog.at_level(logging.ERROR, logger=logger.name):
        exit_code = await _run_application(application, logger)

    assert exit_code == 1
    assert application.state is LifecycleState.STOPPED
    assert database.stop_attempts == 2

    assert events == [
        "configuration.start",
        "database.start",
        "database.stop",
        "database.stop",
        "configuration.stop",
    ]

    assert "AURA startup failed" in caplog.text


@pytest.mark.asyncio
async def test_application_bootstrap_reports_shutdown_failure(
    tmp_path: Path,
    caplog,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.shutdown_failure")
    application = Application(settings, logger)

    events: list[str] = []

    class FailingStopComponent:
        name = "database"

        async def start(self) -> None:
            events.append("database.start")

        async def stop(self) -> None:
            events.append("database.stop")
            raise RuntimeError("Simulated database shutdown failure")

    application.register_component(FailingStopComponent())

    try:
        with caplog.at_level(logging.ERROR, logger=logger.name):
            exit_code = await _run_application(application, logger)

        assert exit_code == 1
        assert application.state is LifecycleState.FAILED

        pending_names = application._lifecycle.pending_cleanup_component_names

        # A failed component must remain pending together with its dependencies.
        assert len(pending_names) > 1
        assert "event_bus" in pending_names
        assert pending_names[-1] == "database"

        assert events == [
            "database.start",
            "database.stop",
        ]

        assert "AURA shutdown failed" in caplog.text
    finally:
        await application.database_manager.stop()


def test_application_registers_core_services(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.core_services")
    application = Application(settings, logger)

    assert application.resolve_service(Settings) is settings
    assert application.resolve_service(logging.Logger) is logger

    assert Settings in application.registered_service_keys
    assert logging.Logger in application.registered_service_keys


def test_application_injects_service_dependencies(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.service_injection")
    application = Application(settings, logger)

    class DatabaseService:
        def __init__(
            self,
            config: Settings,
            service_logger: logging.Logger,
        ) -> None:
            self.config = config
            self.logger = service_logger

    application.register_service_factory(
        DatabaseService,
        DatabaseService,
        dependencies=(Settings, logging.Logger),
    )

    database = application.resolve_service(DatabaseService)

    assert database.config is settings
    assert database.logger is logger


@pytest.mark.asyncio
async def test_application_initializes_factory_created_components(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.component_factory")
    application = Application(settings, logger)

    events: list[str] = []

    class DatabaseComponent(RecordingComponent):
        def __init__(self, config: Settings) -> None:
            super().__init__("database", events)
            self.config = config

    application.register_component_factory(
        DatabaseComponent,
        DatabaseComponent,
        dependencies=(Settings,),
    )

    await application.start()

    database = application.resolve_service(DatabaseComponent)

    assert isinstance(database, DatabaseComponent)
    assert database.config is settings
    assert application.state is LifecycleState.RUNNING

    assert events == ["database.start"]

    await application.shutdown()

    assert application.state is LifecycleState.STOPPED
    assert events == [
        "database.start",
        "database.stop",
    ]


@pytest.mark.asyncio
async def test_application_validates_services_before_component_startup(
    tmp_path: Path,
) -> None:
    from aura.core.exceptions import MissingServiceDependencyError

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.dependency_validation")
    application = Application(settings, logger)

    events: list[str] = []

    class MissingDependency:
        pass

    class DatabaseService:
        def __init__(self, dependency: MissingDependency) -> None:
            self.dependency = dependency

    application.register_component(RecordingComponent("configuration", events))

    application.register_service_factory(
        DatabaseService,
        DatabaseService,
        dependencies=(MissingDependency,),
    )

    with pytest.raises(MissingServiceDependencyError):
        await application.start()

    assert events == []
    assert application.state is LifecycleState.CREATED


@pytest.mark.asyncio
async def test_application_rejects_invalid_component_factory(
    tmp_path: Path,
) -> None:
    from aura.core.exceptions import ComponentRegistrationError

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.invalid_component")
    application = Application(settings, logger)

    class InvalidComponent:
        pass

    application.register_component_factory(
        InvalidComponent,
        InvalidComponent,
    )

    with pytest.raises(ComponentRegistrationError):
        await application.start()

    assert application.state is LifecycleState.CREATED


def test_application_exposes_shared_event_bus(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.event_bus")
    application = Application(settings, logger)

    assert isinstance(application.event_bus, EventBus)

    assert application.event_bus is application.resolve_service(EventBus)

    assert EventBus in application.registered_service_keys

    assert application.event_bus.state is EventBusState.CREATED


@pytest.mark.asyncio
async def test_event_bus_starts_before_application_components(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.event_startup")
    application = Application(settings, logger)

    received: list[str] = []

    async def event_handler(event: ApplicationTestEvent) -> None:
        received.append(event.message)

    application.event_bus.subscribe(
        ApplicationTestEvent,
        event_handler,
    )

    class PublishingComponent:
        name = "publishing_component"

        async def start(self) -> None:
            assert application.event_bus.state is EventBusState.RUNNING

            await application.event_bus.publish(ApplicationTestEvent(message="component started"))

        async def stop(self) -> None:
            pass

    application.register_component(PublishingComponent())

    await application.start()

    assert received == ["component started"]
    assert application.event_bus.state is EventBusState.RUNNING

    await application.shutdown()

    assert application.event_bus.state is EventBusState.STOPPED


@pytest.mark.asyncio
async def test_event_bus_stops_after_other_components(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.event_shutdown")
    application = Application(settings, logger)

    received: list[str] = []

    async def event_handler(event: ApplicationTestEvent) -> None:
        received.append(event.message)

    application.event_bus.subscribe(
        ApplicationTestEvent,
        event_handler,
    )

    class ShutdownPublishingComponent:
        name = "shutdown_publisher"

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            assert application.event_bus.state is EventBusState.RUNNING

            await application.event_bus.publish(ApplicationTestEvent(message="component stopping"))

    application.register_component(ShutdownPublishingComponent())

    await application.start()
    await application.shutdown()

    assert received == ["component stopping"]
    assert application.event_bus.state is EventBusState.STOPPED


@pytest.mark.asyncio
async def test_event_bus_is_rolled_back_when_component_startup_fails(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.event_rollback")
    application = Application(settings, logger)

    class FailingComponent:
        name = "failing_component"

        async def start(self) -> None:
            raise RuntimeError("Simulated component failure")

        async def stop(self) -> None:
            pass

    application.register_component(FailingComponent())

    from aura.core.exceptions import LifecycleStartupError

    with pytest.raises(LifecycleStartupError):
        await application.start()

    assert application.event_bus.state is EventBusState.STOPPED
    assert application.state is LifecycleState.FAILED
    assert application.state_manager.status is StateManagerStatus.STOPPED
    assert application.session_manager.status is SessionManagerStatus.STOPPED


@pytest.mark.asyncio
async def test_event_bus_rejects_publishing_before_application_startup(
    tmp_path: Path,
) -> None:
    from aura.core.exceptions import EventBusStateError

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.event_before_start")
    application = Application(settings, logger)

    with pytest.raises(EventBusStateError):
        await application.event_bus.publish(ApplicationTestEvent(message="too early"))


def test_application_exposes_shared_state_manager(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.state_manager")
    application = Application(settings, logger)

    assert isinstance(application.state_manager, StateManager)

    assert application.state_manager is application.resolve_service(StateManager)

    assert StateManager in application.registered_service_keys

    assert application.state_manager.status is StateManagerStatus.CREATED


@pytest.mark.asyncio
async def test_state_manager_starts_after_event_bus_before_application_components(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.state_startup")
    application = Application(settings, logger)

    received_events: list[StateChanged] = []

    async def handle_state_changed(event: StateChanged) -> None:
        received_events.append(event)

    application.event_bus.subscribe(
        StateChanged,
        handle_state_changed,
    )

    class StateCheckingComponent:
        name = "state_checking_component"

        async def start(self) -> None:
            assert application.event_bus.state is EventBusState.RUNNING
            assert application.state_manager.status is StateManagerStatus.RUNNING

            await application.state_manager.set("application.ready", True)

        async def stop(self) -> None:
            pass

    application.register_component(StateCheckingComponent())

    await application.start()

    assert application.state is LifecycleState.RUNNING
    assert len(received_events) == 1
    assert received_events[0].snapshot.values["application.ready"] is True

    await application.shutdown()

    assert application.state_manager.status is StateManagerStatus.STOPPED


@pytest.mark.asyncio
async def test_state_manager_stops_after_application_components(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.state_shutdown")
    application = Application(settings, logger)

    received_events: list[StateChanged] = []

    async def handle_state_changed(event: StateChanged) -> None:
        received_events.append(event)

    application.event_bus.subscribe(
        StateChanged,
        handle_state_changed,
    )

    class ShutdownStateComponent:
        name = "shutdown_state_component"

        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            assert application.state_manager.status is StateManagerStatus.RUNNING
            assert application.event_bus.state is EventBusState.RUNNING

            await application.state_manager.set(
                "application.shutdown_requested",
                True,
            )

    application.register_component(ShutdownStateComponent())

    await application.start()
    await application.shutdown()

    assert len(received_events) == 1
    assert received_events[0].snapshot.values["application.shutdown_requested"] is True

    assert application.state_manager.status is StateManagerStatus.STOPPED
    assert application.event_bus.state is EventBusState.STOPPED


def test_application_exposes_shared_session_manager(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.session_manager")
    application = Application(settings, logger)

    assert isinstance(application.session_manager, SessionManager)

    assert application.session_manager is application.resolve_service(SessionManager)

    assert SessionManager in application.registered_service_keys

    assert application.session_manager.status is SessionManagerStatus.CREATED


@pytest.mark.asyncio
async def test_session_manager_starts_after_core_services(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.session_startup")
    application = Application(settings, logger)

    received_events: list[SessionCreated] = []

    async def handle_session_created(event: SessionCreated) -> None:
        received_events.append(event)

    application.event_bus.subscribe(
        SessionCreated,
        handle_session_created,
    )

    class SessionCheckingComponent:
        name = "session_checking_component"

        async def start(self) -> None:
            assert application.event_bus.state is EventBusState.RUNNING

            assert application.state_manager.status is StateManagerStatus.RUNNING

            assert application.session_manager.status is SessionManagerStatus.RUNNING

            await application.session_manager.create_session({"source": "startup_component"})

        async def stop(self) -> None:
            pass

    application.register_component(SessionCheckingComponent())

    await application.start()

    assert application.state is LifecycleState.RUNNING
    assert len(received_events) == 1

    assert received_events[0].session.metadata["source"] == "startup_component"

    await application.shutdown()

    assert application.session_manager.status is SessionManagerStatus.STOPPED


@pytest.mark.asyncio
async def test_session_manager_closes_sessions_before_event_bus_shutdown(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.session_shutdown")
    application = Application(settings, logger)

    received_events: list[SessionClosed] = []

    async def handle_session_closed(event: SessionClosed) -> None:
        received_events.append(event)

    application.event_bus.subscribe(
        SessionClosed,
        handle_session_closed,
    )

    class ActiveSessionComponent:
        name = "active_session_component"

        async def start(self) -> None:
            self.session = await application.session_manager.create_session(
                {"purpose": "application_test"}
            )

        async def stop(self) -> None:
            assert application.session_manager.status is SessionManagerStatus.RUNNING
            assert application.state_manager.status is StateManagerStatus.RUNNING
            assert application.event_bus.state is EventBusState.RUNNING

            # The session must still be active while this component shuts down.
            active_session = await application.session_manager.get_session(self.session.session_id)

            assert active_session.status.value == "active"

    component = ActiveSessionComponent()
    application.register_component(component)

    await application.start()

    assert application.session_manager.active_session_count == 1

    await application.shutdown()

    assert len(received_events) == 1

    closed_session = received_events[0].session

    assert closed_session.session_id == component.session.session_id
    assert closed_session.status.value == "closed"

    assert application.session_manager.active_session_count == 0
    assert application.session_manager.status is SessionManagerStatus.STOPPED

    assert application.state_manager.status is StateManagerStatus.STOPPED
    assert application.event_bus.state is EventBusState.STOPPED


@pytest.mark.asyncio
async def test_application_factory_components_follow_dependency_lifecycle_order(
    tmp_path: Path,
) -> None:
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
    )

    logger = logging.getLogger("aura.test.factory_dependency_order")
    application = Application(settings, logger)

    events: list[str] = []

    class DependencyComponent:
        name = "factory_dependency"

        def __init__(self) -> None:
            events.append("dependency.construct")

        async def start(self) -> None:
            events.append("dependency.start")

        async def stop(self) -> None:
            events.append("dependency.stop")

    class DependentComponent:
        name = "factory_dependent"

        def __init__(self, dependency: DependencyComponent) -> None:
            self.dependency = dependency
            events.append("dependent.construct")

        async def start(self) -> None:
            events.append("dependent.start")

        async def stop(self) -> None:
            events.append("dependent.stop")

    # Register the dependent before its dependency to test graph ordering.
    application.register_component_factory(
        DependentComponent,
        DependentComponent,
        dependencies=(DependencyComponent,),
    )
    application.register_component_factory(
        DependencyComponent,
        DependencyComponent,
    )

    await application.start()

    dependency = application.resolve_service(DependencyComponent)
    dependent = application.resolve_service(DependentComponent)

    assert dependent.dependency is dependency

    assert events == [
        "dependency.construct",
        "dependent.construct",
        "dependency.start",
        "dependent.start",
    ]

    await application.shutdown()

    assert events == [
        "dependency.construct",
        "dependent.construct",
        "dependency.start",
        "dependent.start",
        "dependent.stop",
        "dependency.stop",
    ]

    assert application.state is LifecycleState.STOPPED


@pytest.mark.asyncio
async def test_application_shutdown_preserves_dependencies_when_task_drain_times_out(
    tmp_path: Path,
) -> None:
    import asyncio

    from aura.core.event_bus import EventBusState
    from aura.core.exceptions import LifecycleShutdownError
    from aura.core.task_manager import TaskManager, TaskManagerStatus

    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path,
        task_manager_shutdown_timeout_seconds=0.05,
    )

    logger = logging.getLogger("aura.test.shutdown_under_load")
    application = Application(settings, logger)

    task_manager = application.resolve_service(TaskManager)

    operation_started = asyncio.Event()
    release_operation = asyncio.Event()

    async def blocked_operation() -> str:
        operation_started.set()
        await release_operation.wait()
        return "completed"

    await application.start()

    try:
        task = await task_manager.submit_task(
            "shutdown-integration",
            blocked_operation,
        )

        await asyncio.wait_for(operation_started.wait(), timeout=2)

        with pytest.raises(LifecycleShutdownError):
            await application.shutdown()

        # TaskManager must remain in STOPPING after its bounded timeout.
        assert task_manager.status is TaskManagerStatus.STOPPING

        # Dependencies must remain available while TaskManager is draining.
        assert application.event_bus.state is EventBusState.RUNNING
        assert application.state_manager.status is StateManagerStatus.RUNNING

        # Release the task and retry the incomplete application shutdown.
        release_operation.set()

        completed = await asyncio.wait_for(
            task_manager.wait_for_task(task.task_id),
            timeout=2,
        )

        assert completed.status is TaskStatus.COMPLETED

        await asyncio.wait_for(application.shutdown(), timeout=5)

        assert task_manager.status is TaskManagerStatus.STOPPED
        assert application.event_bus.state is EventBusState.STOPPED
        assert application.state_manager.status is StateManagerStatus.STOPPED

    finally:
        release_operation.set()

        if application.state is not LifecycleState.STOPPED:
            await application.shutdown()


def test_application_exposes_public_settings_property(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, environment="testing", data_dir=tmp_path)
    app = Application(settings, logging.getLogger("test.application.settings"))
    assert app.settings is settings
