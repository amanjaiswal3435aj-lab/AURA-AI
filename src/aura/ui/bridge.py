"""Non-blocking background asyncio thread bridge for PySide6 desktop widgets."""

import asyncio
import concurrent.futures
import threading
from collections.abc import Callable, Coroutine
from typing import Any

from PySide6.QtCore import QObject, Signal

from aura.core.application import Application

ProgressEmitter = Callable[[Any], None]


class AsyncTaskHandle(QObject):
    """Qt-thread handle representing one running coroutine on the backend loop."""

    progress = Signal(object)
    succeeded = Signal(object)
    failed = Signal(str)
    cancelled = Signal()
    finished = Signal()

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._future: concurrent.futures.Future[Any] | None = None
        self._done = False

    def _bind_future(self, future: concurrent.futures.Future[Any]) -> None:
        self._future = future

    def _mark_done(self) -> None:
        self._done = True

    @property
    def is_done(self) -> bool:
        """Return whether the coroutine completed and its Qt signals were dispatched."""
        return self._done

    def cancel(self) -> bool:
        """Request cancellation of the background coroutine safely from the GUI thread."""
        if self._future is None or self._done:
            return False
        return self._future.cancel()


class AsyncBackendBridge(QObject):
    """Own a dedicated asyncio thread running AURA's Application without blocking Qt."""

    started = Signal()
    stopped = Signal()
    backend_error = Signal(str)

    def __init__(
        self,
        application: Application,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._application = application
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready_event = threading.Event()
        self._start_error: BaseException | None = None
        self._running = False
        self._lock = threading.Lock()
        self._active_handles: set[AsyncTaskHandle] = set()

    @property
    def application(self) -> Application:
        """Return the AURA Application managed on the backend asyncio loop."""
        return self._application

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """Return the active background asyncio event loop, if started."""
        return self._loop

    @property
    def is_running(self) -> bool:
        """Return whether the background event loop and Application are running."""
        return self._running

    @property
    def active_task_count(self) -> int:
        """Return number of tracked background tasks currently active."""
        return len(self._active_handles)

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._application.start())
        except BaseException as exc:
            self._start_error = exc
            self._ready_event.set()
            loop.close()
            self._loop = None
            return

        self._running = True
        self._ready_event.set()
        try:
            loop.run_forever()
        finally:
            try:
                pending = asyncio.all_tasks(loop)
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True)
                    )
                loop.run_until_complete(self._application.shutdown())
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception as exc:
                self.backend_error.emit(f"Backend shutdown error: {exc}")
            finally:
                self._running = False
                self._loop = None
                loop.close()

    def start(self, *, timeout_seconds: float = 15.0) -> None:
        """Start the background asyncio thread and boot AURA Application."""
        with self._lock:
            if self._running:
                return
            self._ready_event.clear()
            self._start_error = None
            self._thread = threading.Thread(
                target=self._thread_main,
                name="aura-asyncio-loop",
                daemon=True,
            )
            self._thread.start()

        if not self._ready_event.wait(timeout=timeout_seconds):
            raise TimeoutError("Timed out starting AURA background asyncio loop.")
        if self._start_error is not None:
            err = self._start_error
            self._start_error = None
            raise RuntimeError(f"Failed to start AURA Application: {err}") from err

        self.started.emit()

    def stop(self, *, timeout_seconds: float = 15.0) -> None:
        """Cancel active UI tasks, shut down Application, and join the backend thread."""
        with self._lock:
            loop = self._loop
            thread = self._thread
            handles = list(self._active_handles)

        for handle in handles:
            handle.cancel()

        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)

        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_seconds)

        with self._lock:
            self._thread = None
            self._active_handles.clear()

        self.stopped.emit()

    def _release_handle(self, handle: AsyncTaskHandle) -> None:
        with self._lock:
            self._active_handles.discard(handle)

    def submit(
        self,
        coro_factory: Callable[[ProgressEmitter], Coroutine[Any, Any, Any]]
        | Coroutine[Any, Any, Any],
        *,
        on_progress: Callable[[Any], Any] | None = None,
        on_succeeded: Callable[[Any], Any] | None = None,
        on_failed: Callable[[str], Any] | None = None,
        on_cancelled: Callable[[], Any] | None = None,
        on_finished: Callable[[], Any] | None = None,
    ) -> AsyncTaskHandle:
        """Schedule a coroutine on the backend loop with race-free Qt signal binding."""
        loop = self._loop
        if not self._running or loop is None or loop.is_closed():
            if asyncio.iscoroutine(coro_factory):
                coro_factory.close()
            raise RuntimeError("AsyncBackendBridge is not running. Call start() first.")

        handle = AsyncTaskHandle(parent=self)
        if on_progress is not None:
            handle.progress.connect(on_progress)
        if on_succeeded is not None:
            handle.succeeded.connect(on_succeeded)
        if on_failed is not None:
            handle.failed.connect(on_failed)
        if on_cancelled is not None:
            handle.cancelled.connect(on_cancelled)

        # Mark done on the Qt thread on `finished`, guaranteeing prior queued signals ran first.
        handle.finished.connect(handle._mark_done)
        handle.finished.connect(lambda: self._release_handle(handle))
        if on_finished is not None:
            handle.finished.connect(on_finished)

        with self._lock:
            self._active_handles.add(handle)

        def emit_progress(payload: Any) -> None:
            handle.progress.emit(payload)

        async def _runner() -> Any:
            try:
                coro = (
                    coro_factory
                    if asyncio.iscoroutine(coro_factory)
                    else coro_factory(emit_progress)
                )
                result = await coro
            except asyncio.CancelledError:
                handle.cancelled.emit()
                handle.finished.emit()
                raise
            except Exception as exc:
                handle.failed.emit(str(exc))
                handle.finished.emit()
                return None
            else:
                handle.succeeded.emit(result)
                handle.finished.emit()
                return result

        future = asyncio.run_coroutine_threadsafe(_runner(), loop)
        handle._bind_future(future)
        return handle
