"""Tests for application bootstrap and lifecycle integration."""

import logging
from pathlib import Path

import pytest

from aura.core.application import Application, _run_application, main
from aura.core.config import Settings
from aura.core.lifecycle import LifecycleState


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
    assert "Phase 2 application lifecycle completed." in log_content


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
        "configuration.stop",
        "database.stop",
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

    with caplog.at_level(logging.ERROR, logger=logger.name):
        exit_code = await _run_application(application, logger)

    assert exit_code == 1
    assert application.state is LifecycleState.FAILED

    assert application._lifecycle.pending_cleanup_component_names == ("database",)

    assert events == [
        "database.start",
        "database.stop",
    ]

    assert "AURA shutdown failed" in caplog.text
