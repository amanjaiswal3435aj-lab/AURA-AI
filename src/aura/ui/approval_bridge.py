"""Thread-safe ApprovalHandler bridging ToolExecutor to the Qt GUI main thread."""

import asyncio
import threading
from uuid import UUID

from PySide6.QtCore import QObject, Signal

from aura.agent.policy import ApprovalDecision, ApprovalRequest


class DesktopApprovalBridge(QObject):
    """Bridge async tool approval requests safely to a PySide6 dialog on the GUI thread."""

    approval_requested = Signal(object)

    def __init__(
        self,
        *,
        timeout_seconds: float = 120.0,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._timeout_seconds = max(0.05, timeout_seconds)
        self._lock = threading.Lock()
        self._pending: dict[
            UUID,
            tuple[asyncio.AbstractEventLoop, asyncio.Future[ApprovalDecision], ApprovalRequest],
        ] = {}
        self._closed = False

    @property
    def pending_count(self) -> int:
        """Return the number of unresolved approval requests."""
        with self._lock:
            return len(self._pending)

    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        """Emit a Qt signal for user review and await the GUI decision without blocking."""
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._closed:
                return ApprovalDecision(
                    request_id=request.request_id,
                    invocation_id=request.invocation_id,
                    arguments_digest=request.arguments_digest,
                    approved=False,
                    decided_by="desktop_approval_bridge",
                    note="Approval bridge is closed.",
                )
            future: asyncio.Future[ApprovalDecision] = loop.create_future()
            self._pending[request.request_id] = (loop, future, request)

        self.approval_requested.emit(request)

        try:
            async with asyncio.timeout(self._timeout_seconds):
                return await future
        except TimeoutError:
            return ApprovalDecision(
                request_id=request.request_id,
                invocation_id=request.invocation_id,
                arguments_digest=request.arguments_digest,
                approved=False,
                decided_by="desktop_approval_timeout",
                note=(
                    f"Approval request timed out after {self._timeout_seconds:.1f}s "
                    "and was denied automatically."
                ),
            )
        finally:
            with self._lock:
                self._pending.pop(request.request_id, None)

    def resolve(
        self,
        request_id: UUID,
        *,
        approved: bool,
        decided_by: str = "desktop_user",
        note: str | None = None,
        invocation_id: UUID | None = None,
        arguments_digest: str | None = None,
    ) -> bool:
        """Resolve a pending approval request with mandatory invocation and digest binding."""
        with self._lock:
            entry = self._pending.pop(request_id, None)

        if entry is None:
            return False

        loop, future, request = entry
        bound_invocation_id = invocation_id if invocation_id is not None else request.invocation_id
        bound_digest = (
            arguments_digest if arguments_digest is not None else request.arguments_digest
        )
        decision = ApprovalDecision(
            request_id=request_id,
            invocation_id=bound_invocation_id,
            arguments_digest=bound_digest,
            approved=approved,
            decided_by=decided_by,
            note=note,
        )

        def _deliver() -> None:
            if not future.done():
                future.set_result(decision)

        if not loop.is_closed():
            loop.call_soon_threadsafe(_deliver)
            return True
        return False

    def close(self) -> None:
        """Deny all pending requests cleanly during GUI shutdown."""
        with self._lock:
            self._closed = True
            entries = list(self._pending.items())
            self._pending.clear()

        for request_id, (loop, future, request) in entries:
            decision = ApprovalDecision(
                request_id=request_id,
                invocation_id=request.invocation_id,
                arguments_digest=request.arguments_digest,
                approved=False,
                decided_by="desktop_shutdown",
                note="Application shut down before approval was granted.",
            )

            def _deny(
                fut: asyncio.Future[ApprovalDecision] = future,
                dec: ApprovalDecision = decision,
            ) -> None:
                if not fut.done():
                    fut.set_result(dec)

            if not loop.is_closed():
                loop.call_soon_threadsafe(_deny)
