"""Non-blocking background asyncio thread bridge for PySide6 desktop widgets."""

import asyncio
import concurrent.futures
import gc
import logging
import sys
import threading
from collections.abc import Callable, Coroutine
from typing import Any

from PySide6.QtCore import QObject, Signal

from aura.core.application import Application

logger = logging.getLogger(__name__)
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


async def _drain_windows_proactor_transports(loop: asyncio.AbstractEventLoop) -> None:
    """Close lingering Windows Proactor subprocess/pipe transports before loop.close()."""
    if sys.platform != "win32":
        await asyncio.sleep(0)
        return

    from asyncio.base_subprocess import BaseSubprocessTransport
    from asyncio.proactor_events import _ProactorBasePipeTransport

    subprocess_transports: list[BaseSubprocessTransport] = []
    pipe_transports: list[_ProactorBasePipeTransport] = []
    for obj in gc.get_objects():
        if isinstance(obj, BaseSubprocessTransport):
            if getattr(obj, "_loop", None) is loop:
                subprocess_transports.append(obj)
        elif isinstance(obj, _ProactorBasePipeTransport):
            if getattr(obj, "_loop", None) is loop:
                pipe_transports.append(obj)

    for transport in subprocess_transports:
        try:
            if transport.get_returncode() is None:
                transport.terminate()
        except Exception as exc:
            logger.debug("Ignoring subprocess terminate error during loop drain: %s", exc)
        try:
            if not transport.is_closing():
                transport.close()
        except Exception as exc:
            logger.debug("Ignoring subprocess transport close error during loop drain: %s", exc)

    for transport in pipe_transports:
        try:
            if not transport.is_closing():
                transport.close()
        except Exception as exc:
            logger.debug("Ignoring pipe transport close error during loop drain: %s", exc)

    for _ in range(3):
        await asyncio.sleep(0)
    if subprocess_transports or pipe_transports:
        await asyncio.sleep(0.05)
        await asyncio.sleep(0)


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
        self._starting = False
        self._stopping = False
        self._lock = threading.Lock()
        self._active_handles: set[AsyncTaskHandle] = set()
        self._ui_tasks: set[asyncio.Task[Any]] = set()

    @property
    def application(self) -> Application:
        """Return the AURA Application managed on the backend asyncio loop."""
        return self._application

    @property
    def loop(self) -> asyncio.AbstractEventLoop | None:
        """Return the active background asyncio event loop, if started."""
        with self._lock:
            return self._loop

    @property
    def is_running(self) -> bool:
        """Return whether the background event loop and Application are running."""
        with self._lock:
            return self._running and not self._stopping

    @property
    def is_thread_alive(self) -> bool:
        """Return whether the owned background asyncio thread is currently alive."""
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def active_task_count(self) -> int:
        """Return number of tracked background tasks currently active."""
        with self._lock:
            return len(self._active_handles)

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self._lock:
            self._loop = loop
        try:
            loop.run_until_complete(self._application.start())
        except BaseException as exc:
            managed_ollama = getattr(self._application, "_managed_ollama", None)
            if managed_ollama is not None:
                try:
                    managed_ollama.stop_if_owned()
                except Exception as cleanup_exc:
                    logger.debug(
                        "Ignoring managed Ollama cleanup error after start failure: %s",
                        cleanup_exc,
                    )
            episodic = getattr(self._application, "_episodic_store", None)
            if episodic is not None:
                try:
                    episodic.close()
                except Exception as cleanup_exc:
                    logger.debug(
                        "Ignoring EpisodicStore close error after start failure: %s",
                        cleanup_exc,
                    )
            with self._lock:
                self._start_error = exc
                self._running = False
                self._loop = None
            self._ready_event.set()
            loop.close()
            return

        should_run = True
        with self._lock:
            if self._stopping:
                should_run = False
            else:
                self._running = True

        if should_run:
            loop.call_soon(self._ready_event.set)
        else:
            self._ready_event.set()

        try:
            if should_run:
                loop.run_forever()
        finally:
            try:
                with self._lock:
                    ui_tasks = [task for task in self._ui_tasks if not task.done()]
                for task in ui_tasks:
                    task.cancel()
                if ui_tasks:
                    loop.run_until_complete(asyncio.gather(*ui_tasks, return_exceptions=True))
                loop.run_until_complete(self._application.shutdown())
                loop.run_until_complete(loop.shutdown_asyncgens())
                shutdown_exec = getattr(loop, "shutdown_default_executor", None)
                if callable(shutdown_exec):
                    try:
                        loop.run_until_complete(shutdown_exec(timeout=2.0))
                    except TypeError:
                        loop.run_until_complete(shutdown_exec())
                loop.run_until_complete(_drain_windows_proactor_transports(loop))
                remaining = asyncio.all_tasks(loop)
                for task in remaining:
                    task.cancel()
                if remaining:
                    loop.run_until_complete(asyncio.gather(*remaining, return_exceptions=True))
            except Exception as exc:
                self.backend_error.emit(f"Backend shutdown error: {exc}")
            finally:
                with self._lock:
                    self._running = False
                    self._loop = None
                    self._ui_tasks.clear()
                gc.collect()
                loop.close()

    def start(self, *, timeout_seconds: float = 15.0) -> None:
        """Start the background asyncio thread and boot AURA Application."""
        with self._lock:
            if self._stopping:
                raise RuntimeError(
                    "Cannot start AsyncBackendBridge while previous backend thread is still alive."
                )
            if self._running:
                return
            if self._starting:
                raise RuntimeError("AsyncBackendBridge startup is already in progress.")
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError(
                    "Cannot start AsyncBackendBridge while previous backend thread is still alive."
                )
            self._starting = True
            self._stopping = False
            self._ready_event.clear()
            self._start_error = None
            thread = threading.Thread(
                target=self._thread_main,
                name="aura-asyncio-loop",
                daemon=True,
            )
            self._thread = thread
            thread.start()

        try:
            if not self._ready_event.wait(timeout=timeout_seconds):
                raise TimeoutError("Timed out starting AURA background asyncio loop.")
            with self._lock:
                err = self._start_error
                self._start_error = None
            if err is not None:
                thread.join(timeout=1.0)
                with self._lock:
                    if not thread.is_alive():
                        self._thread = None
                raise RuntimeError(f"Failed to start AURA Application: {err}") from err
        finally:
            with self._lock:
                self._starting = False

        self.started.emit()

    def stop(self, *, timeout_seconds: float = 15.0) -> bool:
        """Cancel active UI tasks, shut down Application, and join the backend thread.

        Returns True when the background thread has exited cleanly. If join times out
        while the thread is still alive, returns False without clearing thread ownership
        or falsely emitting ``stopped``.
        """
        with self._lock:
            self._stopping = True
            was_running = self._running
            loop = self._loop
            thread = self._thread
            handles = list(self._active_handles)

        for handle in handles:
            handle.cancel()

        if was_running and loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError as exc:
                logger.debug("Backend event loop already closed during stop(): %s", exc)

        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout_seconds)

        still_alive = thread is not None and thread.is_alive()
        if still_alive:
            self.backend_error.emit(
                f"Backend thread did not exit within {timeout_seconds:.2f}s; shutdown incomplete."
            )
            return False

        with self._lock:
            self._thread = None
            self._running = False
            self._stopping = False
            self._active_handles.clear()

        self.stopped.emit()
        return True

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
        with self._lock:
            loop = self._loop
            running = self._running
            stopping = self._stopping

        if stopping or not running or loop is None or loop.is_closed():
            if asyncio.iscoroutine(coro_factory):
                coro_factory.close()
            if stopping:
                raise RuntimeError("AsyncBackendBridge is stopping and cannot accept new tasks.")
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
            if self._stopping or not self._running or self._loop is None or self._loop.is_closed():
                if asyncio.iscoroutine(coro_factory):
                    coro_factory.close()
                raise RuntimeError("AsyncBackendBridge stopped before task could be scheduled.")
            self._active_handles.add(handle)

        def emit_progress(payload: Any) -> None:
            handle.progress.emit(payload)

        started = False

        async def _runner() -> Any:
            nonlocal started
            started = True
            current_task = asyncio.current_task()
            if current_task is not None:
                with self._lock:
                    self._ui_tasks.add(current_task)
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
            finally:
                if current_task is not None:
                    with self._lock:
                        self._ui_tasks.discard(current_task)

        def _close_unstarted_coroutine(_fut: object) -> None:
            import inspect

            if (
                not started
                and asyncio.iscoroutine(coro_factory)
                and inspect.getcoroutinestate(coro_factory) == inspect.CORO_CREATED
            ):
                coro_factory.close()

        runner_coro = _runner()
        try:
            future = asyncio.run_coroutine_threadsafe(runner_coro, loop)
        except RuntimeError:
            runner_coro.close()
            self._release_handle(handle)
            if asyncio.iscoroutine(coro_factory):
                coro_factory.close()
            raise RuntimeError("AsyncBackendBridge loop closed before task submission.") from None

        if asyncio.iscoroutine(coro_factory):
            future.add_done_callback(_close_unstarted_coroutine)

        handle._bind_future(future)
        return handle
