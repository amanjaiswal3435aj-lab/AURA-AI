"""Windows desktop launcher for AURA AI with single-instance guard and crash logging."""

from __future__ import annotations

import ctypes
import logging
import os
import sys
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

MUTEX_NAME = "Local\\AuraAI_Desktop_SingleInstance"
ERROR_ALREADY_EXISTS = 183
MB_OK = 0x00000000
MB_ICONERROR = 0x00000010
MB_ICONINFORMATION = 0x00000040


def _log_dir() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    target = base / "AURA AI" / "logs"
    try:
        target.mkdir(parents=True, exist_ok=True)
        return target
    except OSError:
        fallback = ROOT / "logs"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _show_message_box(title: str, message: str, flags: int = MB_OK | MB_ICONERROR) -> None:
    try:
        ctypes.windll.user32.MessageBoxW(0, message, title, flags)
    except Exception:
        pass


def _load_dotenv() -> None:
    env_file = ROOT / ".env"
    if not env_file.is_file():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _acquire_single_instance_mutex() -> int | None:
    """Return a Win32 mutex handle if this is the primary instance, else None."""
    try:
        kernel32 = ctypes.windll.kernel32
        kernel32.SetLastError(0)
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        if not handle:
            return 0
        if kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return None
        return int(handle)
    except Exception:
        return 0


def _release_mutex(handle: int | None) -> None:
    if handle:
        try:
            ctypes.windll.kernel32.CloseHandle(handle)
        except Exception:
            pass


def _attach_pythonw_streams(log_path: Path) -> object | None:
    """Ensure pythonw.exe has valid UTF-8 stdout/stderr streams for logs and tracebacks."""
    if sys.stdout is not None and sys.stderr is not None:
        return None
    stream = log_path.open("a", encoding="utf-8", buffering=1)
    header = f"\n--- AURA AI launch at {datetime.now().isoformat(timespec='seconds')} ---\n"
    stream.write(header)
    if sys.stdout is None:
        sys.stdout = stream
    if sys.stderr is None:
        sys.stderr = stream
    return stream


def _record_crash(crash_log: Path, detail: str) -> None:
    stamp = datetime.now().isoformat(timespec="seconds")
    with crash_log.open("a", encoding="utf-8") as fh:
        fh.write(f"\n[{stamp}] AURA AI launcher failure\n{detail}\n")


def _run() -> int:
    logs_dir = _log_dir()
    runtime_log = logs_dir / "launcher.log"
    crash_log = logs_dir / "launcher_crash.log"
    stream = _attach_pythonw_streams(runtime_log)

    mutex_handle = _acquire_single_instance_mutex()
    if mutex_handle is None:
        _show_message_box(
            "AURA AI",
            "AURA AI is already running (check your system tray).",
            MB_OK | MB_ICONINFORMATION,
        )
        return 0

    try:
        _load_dotenv()
        os.environ.setdefault("PYTHONUTF8", "1")

        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AuraAI.Desktop.App")
        except Exception as exc:
            logging.getLogger("aura.launcher").debug("AppUserModelID setup skipped: %s", exc)

        from aura.ui.runner import main

        exit_code = int(main())
        if exit_code != 0:
            _record_crash(
                crash_log,
                f"runner.main() returned exit_code={exit_code}. Check {runtime_log} for details.",
            )
            _show_message_box(
                "AURA AI Failed to Start",
                f"AURA AI exited with code {exit_code}.\n\nLogs:\n{runtime_log}\n{crash_log}",
                MB_OK | MB_ICONERROR,
            )
        return exit_code
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 0
    except Exception:
        tb = traceback.format_exc()
        _record_crash(crash_log, tb)
        _show_message_box(
            "AURA AI Startup Error",
            f"AURA AI encountered an unexpected error.\n\nCrash log:\n{crash_log}",
            MB_OK | MB_ICONERROR,
        )
        return 1
    finally:
        _release_mutex(mutex_handle)
        if stream is not None:
            try:
                stream.flush()
                stream.close()
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(_run())