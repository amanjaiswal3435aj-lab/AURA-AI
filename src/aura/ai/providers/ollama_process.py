"""Managed lifecycle helper for starting and stopping local Ollama on demand."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


def _is_ollama_reachable(base_url: str, timeout: float = 0.5) -> bool:
    tags_url = base_url.rstrip("/") + "/api/tags"
    try:
        with urllib.request.urlopen(tags_url, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except urllib.error.URLError, TimeoutError, OSError:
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

    @property
    def owned_by_aura(self) -> bool:
        return self._owned_by_aura

    def _is_local_host(self) -> bool:
        host = (urlparse(self._base_url).hostname or "").lower()
        return host in {"127.0.0.1", "localhost", "::1", ""}

    def ensure_running(self) -> bool:
        """Ensure Ollama is reachable; spawn `ollama serve` if AURA needs to start it."""
        if not self._enabled or not self._is_local_host():
            return _is_ollama_reachable(self._base_url)

        if _is_ollama_reachable(self._base_url, timeout=0.5):
            self._owned_by_aura = False
            return True

        exe = _resolve_ollama_executable()
        if not exe:
            logger.warning("Ollama executable not found; cannot auto-start Ollama.")
            return False

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            self._proc = subprocess.Popen(
                [exe, "serve"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                creationflags=creationflags,
            )
            self._owned_by_aura = True
        except OSError as exc:
            logger.warning("Failed to start Ollama server (%s): %s", exe, exc)
            self._proc = None
            self._owned_by_aura = False
            return False

        deadline = time.monotonic() + self._startup_timeout_seconds
        while time.monotonic() < deadline:
            if _is_ollama_reachable(self._base_url, timeout=0.5):
                logger.info("Started Ollama server for AURA session (%s).", self._base_url)
                return True
            if self._proc.poll() is not None:
                logger.warning("Ollama process exited early with code %s.", self._proc.returncode)
                break
            time.sleep(0.25)

        logger.warning("Timed out waiting for Ollama server at %s.", self._base_url)
        return False

    def stop_if_owned(self, timeout_seconds: float = 4.0) -> None:
        """Terminate Ollama only if AURA AI started it during this session."""
        proc = self._proc
        owned = self._owned_by_aura
        self._proc = None
        self._owned_by_aura = False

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

        # Also clean up any spawned `ollama app.exe` / runner child if still running on Windows
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/IM", "ollama.exe", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            except OSError:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)
