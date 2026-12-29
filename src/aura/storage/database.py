"""SQLite database lifecycle manager and Alembic migration runner."""

import asyncio
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config as AlembicConfig
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.engine import URL
from sqlalchemy.orm import Session, sessionmaker

from aura.storage.exceptions import (
    DatabaseConfigurationError,
    DatabaseStateError,
    MigrationError,
)

ALEMBIC_DIR = Path(__file__).resolve().parent / "alembic"


class DatabaseConfig(BaseModel):
    """Validated local SQLite database configuration."""

    model_config = ConfigDict(frozen=True, extra="forbid", validate_default=True)

    db_path: Path
    echo: bool = False
    busy_timeout_ms: int = Field(default=5000, ge=100, le=60000)
    auto_migrate: bool = True

    @field_validator("db_path")
    @classmethod
    def normalize_db_path(cls, value: Path) -> Path:
        """Resolve local filesystem paths cleanly."""
        if not str(value).strip():
            raise ValueError("Database path must not be empty.")
        return value.expanduser().resolve()


class DatabaseManager:
    """Manage SQLite engine lifecycle, Alembic migrations, and atomic sessions.

    Implements ``LifecycleComponent``: construction is side-effect free; the
    database directory, engine, and schema migrations initialize on ``start()``.
    """

    def __init__(self, config: DatabaseConfig) -> None:
        if not isinstance(config, DatabaseConfig):
            raise DatabaseConfigurationError("DatabaseManager requires a DatabaseConfig instance.")

        self._config = config
        self._engine: Engine | None = None
        self._session_factory: sessionmaker[Session] | None = None
        self._started = False
        self._stopped = False
        self._lock = asyncio.Lock()
        self._session_cond = threading.Condition()
        self._active_sessions = 0

    @property
    def name(self) -> str:
        """Return the unique application lifecycle component name."""
        return "database_manager"

    @property
    def config(self) -> DatabaseConfig:
        """Return the immutable database configuration."""
        return self._config

    @property
    def is_started(self) -> bool:
        """Return whether the database engine is initialized and active."""
        return self._started and not self._stopped

    @property
    def is_stopped(self) -> bool:
        """Return whether the database manager has been stopped."""
        return self._stopped

    def _build_engine(self) -> Engine:
        """Create a SQLite SQLAlchemy engine configured with FK and WAL pragmas."""
        self._config.db_path.parent.mkdir(parents=True, exist_ok=True)
        db_url = URL.create(
            drivername="sqlite",
            database=str(self._config.db_path),
        )
        busy_timeout = self._config.busy_timeout_ms
        engine = create_engine(
            db_url,
            echo=self._config.echo,
            future=True,
            connect_args={
                "check_same_thread": False,
                "timeout": busy_timeout / 1000.0,
            },
        )

        @event.listens_for(engine, "connect")
        def _configure_sqlite(dbapi_connection, _connection_record) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute(f"PRAGMA busy_timeout={busy_timeout}")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
            finally:
                cursor.close()

        return engine

    def _run_migrations_sync(self, engine: Engine) -> None:
        """Upgrade the SQLite schema to the latest Alembic head revision."""
        alembic_cfg = AlembicConfig()
        alembic_cfg.set_main_option(
            "script_location",
            str(ALEMBIC_DIR).replace("%", "%%"),
        )
        alembic_cfg.set_main_option(
            "sqlalchemy.url",
            engine.url.render_as_string(hide_password=False).replace("%", "%%"),
        )

        try:
            with engine.begin() as connection:
                alembic_cfg.attributes["connection"] = connection
                command.upgrade(alembic_cfg, "head")
        except Exception as exc:
            raise MigrationError(f"Failed to apply database migrations: {exc}") from exc

    def _initialize_sync(self) -> tuple[Engine, sessionmaker[Session]]:
        engine = self._build_engine()
        try:
            if self._config.auto_migrate:
                self._run_migrations_sync(engine)
            session_factory = sessionmaker(
                bind=engine,
                expire_on_commit=False,
                autoflush=False,
            )
            return engine, session_factory
        except Exception:
            engine.dispose()
            raise

    async def start(self) -> None:
        """Initialize the SQLite engine and apply pending migrations."""
        async with self._lock:
            if self._stopped:
                raise DatabaseStateError("DatabaseManager has already been stopped.")
            if self._started:
                return

            engine, session_factory = await asyncio.to_thread(self._initialize_sync)
            self._engine = engine
            self._session_factory = session_factory
            self._started = True

    def _drain_and_dispose_sync(
        self, engine: Engine, *, drain_timeout_seconds: float = 5.0
    ) -> None:
        deadline = time.monotonic() + drain_timeout_seconds
        with self._session_cond:
            while self._active_sessions > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._session_cond.wait(timeout=remaining)
        engine.dispose()

    async def stop(self) -> None:
        """Drain active sessions, dispose the SQLAlchemy engine, and block further checkouts."""
        async with self._lock:
            with self._session_cond:
                self._stopped = True
                self._started = False
                engine = self._engine
                self._engine = None
                self._session_factory = None
            if engine is not None:
                await asyncio.to_thread(self._drain_and_dispose_sync, engine)

    @contextmanager
    def session_scope(self) -> Iterator[Session]:
        """Provide an atomic transactional SQLAlchemy session."""
        with self._session_cond:
            if self._stopped:
                raise DatabaseStateError("DatabaseManager has been stopped.")
            if not self._started or self._session_factory is None:
                raise DatabaseStateError("DatabaseManager is not started. Call start() first.")
            session_factory = self._session_factory
            self._active_sessions += 1

        try:
            session = session_factory()
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()
        finally:
            with self._session_cond:
                self._active_sessions -= 1
                if self._active_sessions == 0:
                    self._session_cond.notify_all()
