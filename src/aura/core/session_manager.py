"""Centralized asynchronous session management for AURA AI."""

import asyncio
from collections.abc import Mapping
from contextvars import ContextVar
from copy import deepcopy
from datetime import UTC, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from aura.core.event_bus import EventBus, EventBusState
from aura.core.exceptions import (
    InvalidSessionMetadataError,
    SessionManagerStateError,
    SessionNotFoundError,
    SessionShutdownError,
    SessionVersionConflictError,
)
from aura.core.session import (
    Session,
    SessionClosed,
    SessionCreated,
    SessionMetadataUpdated,
    SessionStatus,
)


class SessionManagerStatus(StrEnum):
    """Supported Session Manager lifecycle states."""

    CREATED = "created"
    RUNNING = "running"
    STOPPING = "stopping"
    STOPPED = "stopped"


class SessionManager:
    """Manage independent application interaction sessions.

    Session data is stored in memory and isolated by UUID.

    Public operations return detached Session snapshots. Internal session
    records are never exposed directly to callers.

    The manager is a single-use lifecycle component.
    """

    name = "session_manager"

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus

        self._status = SessionManagerStatus.CREATED

        self._active_sessions: dict[UUID, Session] = {}
        self._closed_session_ids: set[UUID] = set()

        self._lock = asyncio.Lock()
        self._shutdown_lock = asyncio.Lock()

        self._drained = asyncio.Event()
        self._drained.set()

        self._active_notifications = 0

        # Prevent notification handlers and their child tasks from
        # initiating shutdown of their own SessionManager.
        self._notification_context: ContextVar[bool] = ContextVar(
            f"aura_session_notification_{id(self)}",
            default=False,
        )

    @property
    def status(self) -> SessionManagerStatus:
        """Return the current Session Manager lifecycle status."""
        return self._status

    @property
    def active_session_count(self) -> int:
        """Return the number of currently active sessions."""
        return len(self._active_sessions)

    @property
    def closed_session_count(self) -> int:
        """Return the number of session identifiers closed during this lifetime."""
        return len(self._closed_session_ids)

    @property
    def active_notifications(self) -> int:
        """Return the number of state-change notification operations in progress."""
        return self._active_notifications

    async def start(self) -> None:
        """Activate session creation and management."""
        async with self._lock:
            if self._status is not SessionManagerStatus.CREATED:
                raise SessionManagerStateError(
                    f"Cannot start Session Manager in '{self._status.value}' state."
                )

            if self._event_bus.state is not EventBusState.RUNNING:
                raise SessionManagerStateError(
                    "Event Bus must be running before Session Manager starts."
                )

            self._status = SessionManagerStatus.RUNNING

    async def stop(self) -> None:
        """Close all remaining active sessions and release manager resources.

        Existing notifications are allowed to finish before active sessions
        are closed.

        Every session closure event is attempted, even if another event
        handler fails or notification dispatch is cancelled.
        """
        if self._notification_context.get():
            raise SessionManagerStateError(
                "Cannot stop Session Manager from within its own session notification."
            )

        # Serialize concurrent shutdown attempts.
        async with self._shutdown_lock:
            async with self._lock:
                if self._status is SessionManagerStatus.STOPPED:
                    return

                if self._status is SessionManagerStatus.CREATED:
                    self._status = SessionManagerStatus.STOPPED
                    return

                if self._status is SessionManagerStatus.RUNNING:
                    self._status = SessionManagerStatus.STOPPING

                elif self._status is not SessionManagerStatus.STOPPING:
                    raise SessionManagerStateError(
                        f"Cannot stop Session Manager in '{self._status.value}' state."
                    )

            # Wait for operations that began before shutdown.
            await self._drained.wait()

            async with self._lock:
                closed_sessions = tuple(
                    self._create_closed_session(session)
                    for session in self._active_sessions.values()
                )

                for session in closed_sessions:
                    self._closed_session_ids.add(session.session_id)

                self._active_sessions.clear()

                if closed_sessions:
                    self._begin_notification()

            notification_failures: tuple[tuple[UUID, Exception], ...] = ()

            cancellation: asyncio.CancelledError | None = None

            if closed_sessions:
                notification_failures, cancellation = await self._publish_shutdown_notifications(
                    closed_sessions
                )

            # The sessions are closed even when notification handlers fail.
            async with self._lock:
                self._status = SessionManagerStatus.STOPPED

            if cancellation is not None:
                if notification_failures:
                    cancellation.add_note(
                        "Session closure notification failures: "
                        + "; ".join(
                            f"{session_id}: {error!r}"
                            for session_id, error in notification_failures
                        )
                    )

                raise cancellation

            if notification_failures:
                raise SessionShutdownError(notification_failures)

    async def create_session(
        self,
        metadata: Mapping[str, object] | None = None,
    ) -> Session:
        """Create a session and publish SessionCreated.

        Return a detached snapshot of the newly created session.
        """
        copied_metadata = self._copy_metadata(metadata)

        async with self._lock:
            self._require_running()

            session_id = uuid4()

            while session_id in self._active_sessions or session_id in self._closed_session_ids:
                session_id = uuid4()

            now = datetime.now(UTC)

            session = Session(
                session_id=session_id,
                status=SessionStatus.ACTIVE,
                created_at=now,
                last_activity_at=now,
                metadata=copied_metadata,
            )

            self._active_sessions[session_id] = session
            self._begin_notification()

        await self._publish_notification(
            SessionCreated(
                session=self._copy_session(session),
            )
        )

        return self._copy_session(session)

    async def get_session(self, session_id: UUID) -> Session:
        """Return an active session by identifier."""
        self._validate_session_id(session_id)

        async with self._lock:
            self._require_readable()

            session = self._active_sessions.get(session_id)

            if session is None:
                raise SessionNotFoundError(session_id)

            return self._copy_session(session)

    async def list_active_sessions(self) -> tuple[Session, ...]:
        """Return detached snapshots of all active sessions.

        Sessions are returned in creation order.
        """
        async with self._lock:
            self._require_readable()

            return tuple(self._copy_session(session) for session in self._active_sessions.values())

    async def update_metadata(
        self,
        session_id: UUID,
        metadata: Mapping[str, object],
        *,
        expected_version: int | None = None,
    ) -> Session:
        """Merge metadata into an active session.

        Successful changes increment the session version once and publish
        one SessionMetadataUpdated event.

        No-op updates do not increment the version or publish an event.
        """
        self._validate_session_id(session_id)
        copied_metadata = self._copy_metadata(metadata)

        async with self._lock:
            self._require_running()

            session = self._active_sessions.get(session_id)

            if session is None:
                raise SessionNotFoundError(session_id)

            self._check_expected_version(
                expected_version,
                session.version,
            )

            changed_keys = tuple(
                key
                for key, value in copied_metadata.items()
                if key not in session.metadata or session.metadata[key] != value
            )

            if not changed_keys:
                return self._copy_session(session)

            merged_metadata = dict(session.metadata)

            for key in changed_keys:
                merged_metadata[key] = copied_metadata[key]

            updated_session = Session(
                session_id=session.session_id,
                status=SessionStatus.ACTIVE,
                created_at=session.created_at,
                last_activity_at=datetime.now(UTC),
                version=session.version + 1,
                metadata=merged_metadata,
            )

            self._active_sessions[session_id] = updated_session
            self._begin_notification()

        await self._publish_notification(
            SessionMetadataUpdated(
                session=self._copy_session(updated_session),
                changed_keys=changed_keys,
            )
        )

        return self._copy_session(updated_session)

    async def close_session(self, session_id: UUID) -> bool:
        """Close an active session.

        Return True when the session is closed.

        Return False when the session was already closed.

        Raise SessionNotFoundError when the identifier is unknown.
        """
        self._validate_session_id(session_id)

        async with self._lock:
            self._require_running()

            if session_id in self._closed_session_ids:
                return False

            session = self._active_sessions.get(session_id)

            if session is None:
                raise SessionNotFoundError(session_id)

            closed_session = self._create_closed_session(session)

            del self._active_sessions[session_id]
            self._closed_session_ids.add(session_id)

            self._begin_notification()

        await self._publish_notification(
            SessionClosed(
                session=self._copy_session(closed_session),
            )
        )

        return True

    def _create_closed_session(self, session: Session) -> Session:
        """Create a closed snapshot from an active session."""
        closed_at = datetime.now(UTC)

        return Session(
            session_id=session.session_id,
            status=SessionStatus.CLOSED,
            created_at=session.created_at,
            last_activity_at=closed_at,
            closed_at=closed_at,
            version=session.version + 1,
            metadata=dict(session.metadata),
        )

    @staticmethod
    def _copy_session(session: Session) -> Session:
        """Return a detached snapshot of a session."""
        return Session(
            session_id=session.session_id,
            status=session.status,
            created_at=session.created_at,
            last_activity_at=session.last_activity_at,
            closed_at=session.closed_at,
            version=session.version,
            metadata=dict(session.metadata),
        )

    @staticmethod
    def _copy_metadata(
        metadata: Mapping[str, object] | None,
    ) -> dict[str, object]:
        """Validate and defensively copy session metadata."""
        if metadata is None:
            return {}

        if not isinstance(metadata, Mapping):
            raise InvalidSessionMetadataError("Session metadata must be supplied as a mapping.")

        for key in metadata:
            if not isinstance(key, str) or not key.strip():
                raise InvalidSessionMetadataError(
                    "Session metadata keys must be non-empty strings."
                )

        try:
            return deepcopy(dict(metadata))

        except Exception as error:
            raise InvalidSessionMetadataError(
                "Session metadata values must support deep copying."
            ) from error

    def _begin_notification(self) -> None:
        """Track a notification before releasing the session lock."""
        self._active_notifications += 1
        self._drained.clear()

    async def _publish_notification(self, event: object) -> None:
        """Publish an event and release notification tracking."""
        token = self._notification_context.set(True)

        try:
            await self._event_bus.publish(event)  # type: ignore[arg-type]

        finally:
            self._notification_context.reset(token)
            await self._finish_notification()

    async def _publish_shutdown_notifications(
        self,
        sessions: tuple[Session, ...],
    ) -> tuple[
        tuple[tuple[UUID, Exception], ...],
        asyncio.CancelledError | None,
    ]:
        """Publish all shutdown closure events.

        Ordinary dispatch failures and cancellation are collected so
        every session closure notification receives an attempt.
        """
        token = self._notification_context.set(True)

        failures: list[tuple[UUID, Exception]] = []
        cancellation: asyncio.CancelledError | None = None

        try:
            for session in sessions:
                try:
                    await self._event_bus.publish(
                        SessionClosed(
                            session=session,
                        )
                    )

                except asyncio.CancelledError as error:
                    if cancellation is None:
                        cancellation = error

                    else:
                        cancellation.add_note(
                            "An additional cancellation occurred during "
                            "session shutdown notification."
                        )

                except Exception as error:
                    failures.append((session.session_id, error))

        finally:
            self._notification_context.reset(token)
            await self._finish_notification()

        return tuple(failures), cancellation

    async def _finish_notification(self) -> None:
        """Release tracking after notification dispatch."""
        async with self._lock:
            self._active_notifications -= 1

            if self._active_notifications == 0:
                self._drained.set()

    def _require_running(self) -> None:
        """Require RUNNING status for session mutations."""
        if self._status is not SessionManagerStatus.RUNNING:
            raise SessionManagerStateError(
                "Session mutation requires RUNNING status; "
                f"current status is '{self._status.value}'."
            )

    def _require_readable(self) -> None:
        """Allow reads while running or while existing notifications drain."""
        if self._status not in (
            SessionManagerStatus.RUNNING,
            SessionManagerStatus.STOPPING,
        ):
            raise SessionManagerStateError(
                "Session reads require RUNNING or STOPPING status; "
                f"current status is '{self._status.value}'."
            )

    @staticmethod
    def _validate_session_id(session_id: UUID) -> None:
        """Validate a session identifier."""
        if not isinstance(session_id, UUID):
            raise TypeError("Session identifiers must be UUID instances.")

    @staticmethod
    def _check_expected_version(
        expected_version: int | None,
        current_version: int,
    ) -> None:
        """Reject invalid or outdated session versions."""
        if expected_version is None:
            return

        if type(expected_version) is not int or expected_version < 0:
            raise ValueError("Expected session version must be a non-negative integer.")

        if expected_version != current_version:
            raise SessionVersionConflictError(
                expected_version=expected_version,
                current_version=current_version,
            )
