"""Managed lifecycle helper for starting and stopping local Ollama on demand."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _is_ollama_reachable(base_url: str, timeout: float = 0.5) -> bool:
    tags_url = base_url.rstrip("/") + "/api/tags"
    try:
        with _NO_PROXY_OPENER.open(tags_url, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def _resolve_ollama_executable() -> str | None:
    found = shutil.which("ollama")
    if found:
        return found
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    if local_app_data:
        candidate = Path(local_app_data) / "Programs" / "Ollama" / "ollama.exe"
        if candidate.exists():
            return str(candidate)
    return None


class ManagedOllamaProcess:
    """Starts `ollama serve` if not already running and stops it when AURA quits."""

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:11434",
        *,
        enabled: bool = True,
        startup_timeout_seconds: float = 10.0,
    ) -> None:
        self._base_url = base_url.rstrip("/") or "http://127.0.0.1:11434"
        self._enabled = bool(enabled)
        self._startup_timeout_seconds = max(1.0, float(startup_timeout_seconds))
        self._proc: subprocess.Popen[bytes] | None = None
        self._owned_by_aura = False
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._bg_thread: threading.Thread | None = None

    @staticmethod
    def should_auto_manage(environment: str | None = None) -> bool:
        """Return False during automated test runs or when explicitly disabled."""
        disabled = os.environ.get("AURA_DISABLE_MANAGED_OLLAMA", "").strip().lower()
        if disabled in {"1", "true", "yes"}:
            return False
        if (environment or "").strip().lower() == "testing":
            return False
        return not bool(os.environ.get("PYTEST_CURRENT_TEST"))

    @property
    def owned_by_aura(self) -> bool:
        return self._owned_by_aura

    def _is_local_host(self) -> bool:
        host = (urlparse(self._base_url).hostname or "").lower()
        return host in {"127.0.0.1", "localhost", "::1", ""}

    def start_in_background(self) -> bool:
        """Warm up local Ollama on a daemon thread without blocking Application.start()."""
        if not self._enabled or not self._is_local_host():
            return False

        with self._lock:
            if self._bg_thread is not None and self._bg_thread.is_alive():
                return True
            self._stop_event.clear()
            thread = threading.Thread(
                target=self.ensure_running,
                name="aura-ollama-warmup",
                daemon=True,
            )
            self._bg_thread = thread
            thread.start()
            return True

    def ensure_running(self) -> bool:
        """Ensure Ollama is reachable; spawn `ollama serve` if AURA needs to start it."""
        if not self._enabled or not self._is_local_host():
            return _is_ollama_reachable(self._base_url)

        if self._stop_event.is_set():
            return False

        if _is_ollama_reachable(self._base_url, timeout=0.5):
            with self._lock:
                self._owned_by_aura = False
            return True

        exe = _resolve_ollama_executable()
        if not exe:
            logger.warning("Ollama executable not found; cannot auto-start Ollama.")
            return False

        if self._stop_event.is_set():
            return False

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.Popen(
                [exe, "serve"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except OSError as exc:
            logger.warning("Failed to start Ollama server (%s): %s", exe, exc)
            with self._lock:
                self._proc = None
                self._owned_by_aura = False
            return False

        with self._lock:
            self._proc = proc
            self._owned_by_aura = True

        deadline = time.monotonic() + self._startup_timeout_seconds
        while time.monotonic() < deadline and not self._stop_event.is_set():
            if _is_ollama_reachable(self._base_url, timeout=0.5):
                logger.info("Started Ollama server for AURA session (%s).", self._base_url)
                return True
            if proc.poll() is not None:
                logger.warning("Ollama process exited early with code %s.", proc.returncode)
                return False
            self._stop_event.wait(0.25)

        if self._stop_event.is_set():
            return False

        logger.warning("Timed out waiting for Ollama server at %s.", self._base_url)
        return False

    def stop_if_owned(self, timeout_seconds: float = 4.0) -> None:
        """Terminate Ollama only if AURA AI started it during this session."""
        self._stop_event.set()
        with self._lock:
            bg_thread = self._bg_thread

        if (
            bg_thread is not None
            and bg_thread.is_alive()
            and bg_thread is not threading.current_thread()
        ):
            bg_thread.join(timeout=min(timeout_seconds, 1.5))

        with self._lock:
            proc = self._proc
            owned = self._owned_by_aura
            self._proc = None
            self._owned_by_aura = False
            self._bg_thread = None

        if not owned or proc is None:
            return

        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2.0)
            except OSError as exc:
                logger.debug("Error stopping managed Ollama process: %s", exc)

        # Clean up any child runner spawned by our owned PID without killing unrelated Ollama.
        if os.name == "nt" and getattr(proc, "pid", None):
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except OSError:
                logger.debug("Suppressed non-fatal taskkill error", exc_info=True)