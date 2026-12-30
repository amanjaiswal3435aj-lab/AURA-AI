"""Controlled Windows application, window, and UI control management tools."""

import asyncio
import ctypes
import logging
import os
import subprocess
import sys
from collections import deque
from collections.abc import Collection
from ctypes import wintypes
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

import psutil
from pydantic import Field

from aura.tools.base import BaseTool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import is_reparse_point_or_symlink

logger = logging.getLogger(__name__)

if sys.platform == "win32":
    import winreg
else:
    winreg = None  # type: ignore[assignment]

_DEFAULT_PROTECTED_PROCESSES: frozenset[str] = frozenset(
    {
        "system",
        "idle",
        "registry",
        "smss.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "services.exe",
        "lsass.exe",
        "svchost.exe",
        "dwm.exe",
        "explorer.exe",
        "taskmgr.exe",
        "sihost.exe",
        "fontdrvhost.exe",
        "audiodg.exe",
        "memory compression",
    }
)

_WELL_KNOWN_APPS: tuple[tuple[str, str], ...] = (
    ("notepad.exe", "Notepad"),
    ("calc.exe", "Calculator"),
    ("mspaint.exe", "Paint"),
    ("code.exe", "Visual Studio Code"),
    ("msedge.exe", "Microsoft Edge"),
    ("chrome.exe", "Google Chrome"),
    ("firefox.exe", "Mozilla Firefox"),
)

_SW_RESTORE = 9
_SW_MINIMIZE = 6
_SW_MAXIMIZE = 3
_WM_CLOSE = 0x0010
_WM_SETTEXT = 0x000C
_WM_GETTEXT = 0x000D
_WM_GETTEXTLENGTH = 0x000E
_BM_CLICK = 0x00F5

_CREATE_TIME_TOLERANCE_SECONDS = 0.05

WindowAction = Literal["minimize", "maximize", "restore", "move_resize"]
UIControlAction = Literal["click", "focus", "set_text", "read_text"]

_LRESULT = ctypes.c_ssize_t
_WNDENUMPROC = (
    ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    if sys.platform == "win32"
    else None
)

_USER32_CACHE: ctypes.WinDLL | None = None


def _get_win32_user32() -> ctypes.WinDLL:
    """Return a privately loaded user32 WinDLL with explicit 64-bit-safe signatures."""
    global _USER32_CACHE
    if sys.platform != "win32":
        raise ToolExecutionError("Win32ApplicationBackend requires Microsoft Windows.")
    if _USER32_CACHE is not None:
        return _USER32_CACHE

    user32 = ctypes.WinDLL("user32", use_last_error=True)

    user32.IsWindow.argtypes = [wintypes.HWND]
    user32.IsWindow.restype = wintypes.BOOL

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL

    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL

    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL

    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int

    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int

    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int

    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    if _WNDENUMPROC is None:
        raise ToolExecutionError("Win32 WNDENUMPROC callback type is unavailable.")
    user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL

    user32.EnumChildWindows.argtypes = [wintypes.HWND, _WNDENUMPROC, wintypes.LPARAM]
    user32.EnumChildWindows.restype = wintypes.BOOL

    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL

    user32.MoveWindow.argtypes = [
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.BOOL,
    ]
    user32.MoveWindow.restype = wintypes.BOOL

    user32.PostMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.PostMessageW.restype = wintypes.BOOL

    user32.SendMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.SendMessageW.restype = _LRESULT

    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(_LRESULT),
    ]
    user32.SendMessageTimeoutW.restype = _LRESULT

    user32.SetFocus.argtypes = [wintypes.HWND]
    user32.SetFocus.restype = wintypes.HWND

    _USER32_CACHE = user32
    return user32


def _normalize_app_name(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    return cleaned.rsplit("/", maxsplit=1)[-1].strip().lower()


def _is_path_specification(raw: str) -> bool:
    stripped = raw.strip()
    return ("\\" in stripped) or ("/" in stripped) or (len(stripped) >= 2 and stripped[1] == ":")


def _normalize_canonical_path(raw_path: str | Path) -> str:
    text = str(raw_path).strip().strip('"')
    if not text:
        return ""
    try:
        resolved = str(Path(text).expanduser().resolve(strict=False))
    except OSError:
        resolved = os.path.normpath(text)
    return os.path.normcase(os.path.normpath(resolved))


def _app_variants(raw: str) -> set[str]:
    base = _normalize_app_name(raw)
    if not base:
        return set()
    if base.endswith(".exe"):
        return {base, base[:-4]}
    return {base, f"{base}.exe"}


def _trusted_system_roots() -> tuple[Path, ...]:
    """Return canonical Windows system and standard application install directories."""
    if sys.platform != "win32":
        return ()
    candidates: list[str] = []
    system_root = os.environ.get("SystemRoot") or r"C:\Windows"
    candidates.extend(
        [
            os.path.join(system_root, "System32"),
            os.path.join(system_root, "SysWOW64"),
            system_root,
        ]
    )
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        val = os.environ.get(env_key)
        if val:
            candidates.append(val)
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        candidates.append(os.path.join(local_app, "Programs"))

    roots: list[Path] = []
    seen: set[str] = set()
    for raw in candidates:
        p = Path(raw)
        if not p.is_dir():
            continue
        resolved = p.resolve()
        key = os.path.normcase(str(resolved))
        if key not in seen:
            seen.add(key)
            roots.append(resolved)
    return tuple(roots)


def _is_path_in_trusted_roots(executable_path: Path, trusted_roots: tuple[Path, ...]) -> bool:
    try:
        resolved = executable_path.resolve(strict=False)
    except OSError:
        return False
    norm_exe = os.path.normcase(str(resolved))
    for root in trusted_roots:
        norm_root = os.path.normcase(str(root))
        if norm_exe == norm_root or norm_exe.startswith(norm_root + os.sep):
            return True
    return False


class _AppBoundaryGuard:
    """Defense-in-depth validator mirroring PolicyEngine process/app boundaries."""

    def __init__(
        self,
        allowed_applications: Collection[str] = (),
        protected_processes: Collection[str] = _DEFAULT_PROTECTED_PROCESSES,
        *,
        allow_unrestricted_applications: bool = False,
    ) -> None:
        self._allowed_names: frozenset[str] = frozenset(
            norm
            for item in allowed_applications
            if not _is_path_specification(item) and (norm := _normalize_app_name(item))
        )
        self._allowed_paths: frozenset[str] = frozenset(
            norm
            for item in allowed_applications
            if _is_path_specification(item) and (norm := _normalize_canonical_path(item))
        )
        self._allowed_path_names: frozenset[str] = frozenset(
            norm for item in allowed_applications if (norm := _normalize_app_name(item))
        )
        self._protected: frozenset[str] = frozenset(
            norm for item in protected_processes if (norm := _normalize_app_name(item))
        )
        self._allow_unrestricted = bool(allow_unrestricted_applications)

    @property
    def has_explicit_paths(self) -> bool:
        return bool(self._allowed_paths)

    def is_protected(self, app_or_process: str) -> bool:
        variants = _app_variants(app_or_process)
        if not variants:
            return False
        return any(bool(variants & _app_variants(p)) for p in self._protected)

    def is_allowed(self, app_or_process: str) -> bool:
        if self.is_protected(app_or_process):
            return False
        if not self._allowed_path_names:
            if self._allow_unrestricted:
                return bool(_app_variants(app_or_process))
            return False
        if _is_path_specification(app_or_process):
            canonical = _normalize_canonical_path(app_or_process)
            if canonical in self._allowed_paths:
                return True
            if self._allowed_names:
                variants = _app_variants(app_or_process)
                return any(bool(variants & _app_variants(a)) for a in self._allowed_names)
            return False

        variants = _app_variants(app_or_process)
        if not variants:
            return False
        return any(bool(variants & _app_variants(a)) for a in self._allowed_path_names)

    def is_executable_allowed(self, executable_path: str) -> bool:
        """Verify a concrete canonical executable path against allowlist & protections."""
        if not executable_path or not executable_path.strip():
            return False
        if self.is_protected(executable_path):
            return False
        if not self._allowed_path_names and self._allow_unrestricted:
            return True
        canonical = _normalize_canonical_path(executable_path)
        if canonical in self._allowed_paths:
            return True
        # If allowlist contains path-pinned entries for this basename, require exact path match.
        exe_variants = _app_variants(executable_path)
        pinned_for_basename = any(
            bool(exe_variants & _app_variants(p)) for p in self._allowed_paths
        )
        if pinned_for_basename and not any(
            bool(exe_variants & _app_variants(name)) for name in self._allowed_names
        ):
            return False
        return any(bool(exe_variants & _app_variants(name)) for name in self._allowed_names)

    def ensure_allowed(self, app_or_process: str, *, label: str = "Application") -> None:
        if self.is_protected(app_or_process):
            raise ToolExecutionError(
                f"{label} '{app_or_process}' is a protected OS process and cannot be modified."
            )
        if not self.is_allowed(app_or_process):
            raise ToolExecutionError(
                f"{label} '{app_or_process}' is not in the configured allowed_applications list."
            )

    def ensure_executable_allowed(
        self,
        executable_path: str,
        *,
        label: str = "Executable",
    ) -> None:
        if not executable_path or not executable_path.strip():
            raise ToolExecutionError(f"{label} identity could not be verified.")
        if self.is_protected(executable_path):
            raise ToolExecutionError(
                f"{label} '{executable_path}' belongs to a protected OS process."
            )
        if not self.is_executable_allowed(executable_path):
            raise ToolExecutionError(
                f"{label} '{executable_path}' is not authorized by allowed_applications."
            )

    def matching_pinned_path(self, app_name: str) -> str | None:
        """Return an explicitly allowlisted canonical path matching app_name, if any."""
        if _is_path_specification(app_name):
            canonical = _normalize_canonical_path(app_name)
            return canonical if canonical in self._allowed_paths else None
        variants = _app_variants(app_name)
        for pinned in sorted(self._allowed_paths):
            if variants & _app_variants(pinned):
                return pinned
        return None


class ProcessIdentityInfo(StrictToolModel):
    """Verified OS process identity binding PID, creation timestamp, and executable path."""

    pid: int = Field(ge=1)
    process_name: str = Field(min_length=1)
    executable_path: str = Field(min_length=1)
    create_time: float = Field(gt=0.0)


class InstalledAppInfo(StrictToolModel):
    """Metadata for one discovered installed Windows application."""

    app_name: str
    display_name: str
    executable_path: str
    source: str


class DiscoverInstalledAppsInput(StrictToolModel):
    """Filter discovered Windows applications by optional name query."""

    query: str | None = Field(default=None, max_length=100)
    limit: int = Field(default=50, ge=1, le=200)


class DiscoverInstalledAppsOutput(StrictToolModel):
    """Discovered installed Windows applications."""

    apps: tuple[InstalledAppInfo, ...]
    total_found: int = Field(ge=0)
    returned_count: int = Field(ge=0)


class LaunchApplicationInput(StrictToolModel):
    """Launch an allowlisted Windows application without shell expansion."""

    app_name: str = Field(min_length=1, max_length=260)
    arguments: tuple[str, ...] = Field(default=(), max_length=16)


class LaunchApplicationOutput(StrictToolModel):
    """Outcome of launching an allowlisted Windows application."""

    app_name: str
    executable_path: str
    pid: int = Field(ge=0)
    launched: bool


class WindowInfo(StrictToolModel):
    """Snapshot of one top-level desktop window."""

    hwnd: int = Field(ge=0)
    title: str
    pid: int = Field(ge=0)
    process_name: str
    is_visible: bool
    is_minimized: bool
    is_maximized: bool
    left: int
    top: int
    width: int = Field(ge=0)
    height: int = Field(ge=0)
    executable_path: str | None = None
    create_time: float | None = None


class ListWindowsInput(StrictToolModel):
    """Filter open visible desktop windows by process name or title."""

    app_name: str | None = Field(default=None, max_length=260)
    title_contains: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=50, ge=1, le=200)


class ListWindowsOutput(StrictToolModel):
    """Open desktop windows matching the optional filter."""

    windows: tuple[WindowInfo, ...]
    returned_count: int = Field(ge=0)


class ActivateWindowInput(StrictToolModel):
    """Bring a supported application's window to the foreground."""

    app_name: str = Field(min_length=1, max_length=260)
    title_contains: str | None = Field(default=None, max_length=200)
    hwnd: int | None = Field(default=None, ge=1)


class ActivateWindowOutput(StrictToolModel):
    """Result of activating a target application window."""

    window: WindowInfo
    activated: bool


class ManageWindowInput(StrictToolModel):
    """Minimize, maximize, restore, or move/resize an allowlisted window."""

    app_name: str = Field(min_length=1, max_length=260)
    action: WindowAction
    title_contains: str | None = Field(default=None, max_length=200)
    hwnd: int | None = Field(default=None, ge=1)
    x: int | None = None
    y: int | None = None
    width: int | None = Field(default=None, ge=100, le=7680)
    height: int | None = Field(default=None, ge=100, le=4320)


class ManageWindowOutput(StrictToolModel):
    """Result after updating a target window's state or bounds."""

    window: WindowInfo
    action: WindowAction
    applied: bool


class CloseApplicationInput(StrictToolModel):
    """Close running instances of an allowlisted application under policy."""

    app_name: str = Field(min_length=1, max_length=260)
    force: bool = False
    timeout_seconds: float = Field(default=5.0, gt=0.0, le=30.0)
    pid: int | None = Field(default=None, ge=1)
    create_time: float | None = Field(default=None, gt=0.0)


class CloseApplicationReport(StrictToolModel):
    """Backend outcome distinguishing closed processes from those still running."""

    closed_processes: tuple[ProcessIdentityInfo, ...] = ()
    remaining_processes: tuple[ProcessIdentityInfo, ...] = ()


class CloseApplicationOutput(StrictToolModel):
    """Summary of processes closed and remaining open for an allowlisted application."""

    app_name: str
    closed_pids: tuple[int, ...]
    closed_count: int = Field(ge=0)
    remaining_pids: tuple[int, ...] = ()
    remaining_count: int = Field(default=0, ge=0)
    forced: bool
    closed_processes: tuple[ProcessIdentityInfo, ...] = ()
    remaining_processes: tuple[ProcessIdentityInfo, ...] = ()


class InteractUIControlInput(StrictToolModel):
    """Interact with a named Win32 UI control inside an allowlisted window."""

    app_name: str = Field(min_length=1, max_length=260)
    control_name: str = Field(min_length=1, max_length=200)
    action: UIControlAction
    text: str | None = Field(default=None, max_length=4000)
    title_contains: str | None = Field(default=None, max_length=200)
    hwnd: int | None = Field(default=None, ge=1)


class InteractUIControlOutput(StrictToolModel):
    """Result of interacting with a child UI control."""

    app_name: str
    window_title: str
    control_name: str
    action: UIControlAction
    succeeded: bool
    observed_text: str | None = None


class UIControlSnapshot(StrictToolModel):
    """Compact UI Automation or Win32 control entry inside a desktop window."""

    index: int
    name: str
    control_type: str
    automation_id: str = ""
    enabled: bool = True
    offscreen: bool = False
    rect: tuple[int, int, int, int] = (0, 0, 0, 0)
    value_preview: str = ""


class InspectWindowUIInput(StrictToolModel):
    """Inspect interactive UI controls in a target or foreground desktop window."""

    app_name: str | None = Field(default=None, min_length=1, max_length=260)
    title_contains: str | None = Field(default=None, min_length=1, max_length=200)
    hwnd: int | None = Field(default=None, ge=1)
    max_controls: int = Field(default=40, ge=1, le=80)


class InspectWindowUIOutput(StrictToolModel):
    """Observed desktop window metadata and interactive UI controls."""

    hwnd: int
    app_name: str
    window_title: str
    backend_mode: str
    controls: list[UIControlSnapshot]
    total_found: int
    truncated: bool = False


@runtime_checkable
class WindowsAppBackend(Protocol):
    """Injectable OS backend for application discovery, windowing, and UI controls."""

    def discover_installed_apps(
        self,
        *,
        query: str | None,
        limit: int,
    ) -> tuple[tuple[InstalledAppInfo, ...], int]: ...

    def resolve_executable(self, app_name: str) -> InstalledAppInfo | None: ...

    def launch_application(
        self,
        executable_path: str,
        arguments: tuple[str, ...],
    ) -> int: ...

    def list_windows(
        self,
        *,
        app_name: str | None,
        title_contains: str | None,
        limit: int,
    ) -> tuple[WindowInfo, ...]: ...

    def activate_window(self, hwnd: int) -> WindowInfo: ...

    def manage_window(
        self,
        hwnd: int,
        action: WindowAction,
        *,
        x: int | None,
        y: int | None,
        width: int | None,
        height: int | None,
    ) -> WindowInfo: ...

    def close_application(
        self,
        app_name: str,
        *,
        force: bool,
        timeout_seconds: float,
        pid: int | None = None,
        create_time: float | None = None,
        expected_executable_path: str | None = None,
    ) -> CloseApplicationReport | tuple[int, ...]: ...

    def interact_ui_control(
        self,
        hwnd: int,
        *,
        control_name: str,
        action: UIControlAction,
        text: str | None,
    ) -> tuple[bool, str | None]: ...


class Win32ApplicationBackend:
    """Native Windows backend using winreg, typed ctypes user32, subprocess, and psutil."""

    @staticmethod
    def _ensure_windows() -> None:
        if sys.platform != "win32":
            raise ToolExecutionError("Win32ApplicationBackend requires Microsoft Windows.")

    @staticmethod
    def _inspect_process_identity(proc: psutil.Process) -> ProcessIdentityInfo | None:
        """Return verified (pid, name, canonical_exe, create_time) or None if unverifiable."""
        try:
            pid = int(proc.pid)
            if pid <= 0:
                return None
            name = str(proc.name() or "").strip()
            raw_exe = str(proc.exe() or "").strip()
            ctime = float(proc.create_time())
        except psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError:
            return None

        if not name or not raw_exe or ctime <= 0.0:
            return None
        try:
            canonical_exe = str(Path(raw_exe).resolve(strict=False))
        except OSError:
            return None
        return ProcessIdentityInfo(
            pid=pid,
            process_name=name,
            executable_path=canonical_exe,
            create_time=ctime,
        )

    @classmethod
    def _verify_live_identity(cls, expected: ProcessIdentityInfo) -> psutil.Process | None:
        """Re-verify PID, creation timestamp, and canonical exe to prevent PID reuse."""
        try:
            proc = psutil.Process(expected.pid)
        except psutil.NoSuchProcess, psutil.AccessDenied:
            return None
        live = cls._inspect_process_identity(proc)
        if live is None:
            return None
        if abs(live.create_time - expected.create_time) > _CREATE_TIME_TOLERANCE_SECONDS:
            return None
        if _normalize_canonical_path(live.executable_path) != _normalize_canonical_path(
            expected.executable_path
        ):
            return None
        return proc

    def _collect_registry_apps(self) -> list[InstalledAppInfo]:
        if winreg is None:
            return []
        found: list[InstalledAppInfo] = []
        subkey_path = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
        for hive_name, hive in (
            ("HKLM", winreg.HKEY_LOCAL_MACHINE),
            ("HKCU", winreg.HKEY_CURRENT_USER),
        ):
            try:
                root_key = winreg.OpenKey(hive, subkey_path)
            except OSError:
                continue
            with root_key:
                idx = 0
                while True:
                    try:
                        sub_name = winreg.EnumKey(root_key, idx)
                    except OSError:
                        break
                    idx += 1
                    try:
                        with winreg.OpenKey(root_key, sub_name) as app_key:
                            raw_val, _ = winreg.QueryValueEx(app_key, "")
                    except OSError:
                        continue
                    exe_str = os.path.expandvars(str(raw_val).strip().strip('"'))
                    if not exe_str:
                        continue
                    exe_path = Path(exe_str)
                    if not exe_path.is_file() or exe_path.suffix.lower() != ".exe":
                        continue
                    if is_reparse_point_or_symlink(exe_path):
                        continue
                    found.append(
                        InstalledAppInfo(
                            app_name=sub_name.lower(),
                            display_name=exe_path.stem,
                            executable_path=str(exe_path.resolve()),
                            source=f"registry:{hive_name}",
                        )
                    )
        return found

    @staticmethod
    def _find_in_trusted_roots(exe_name: str, roots: tuple[Path, ...]) -> Path | None:
        """Locate an executable only inside trusted system directories (never CWD/PATH)."""
        clean_name = _normalize_app_name(exe_name)
        if not clean_name.endswith(".exe"):
            clean_name = f"{clean_name}.exe"
        for root in roots:
            candidate = root / clean_name
            if candidate.is_file() and not is_reparse_point_or_symlink(candidate):
                resolved = candidate.resolve()
                if _is_path_in_trusted_roots(resolved, roots):
                    return resolved
        return None

    def _collect_all_apps(self) -> list[InstalledAppInfo]:
        self._ensure_windows()
        by_name: dict[str, InstalledAppInfo] = {}
        for info in self._collect_registry_apps():
            by_name.setdefault(info.app_name, info)

        trusted_roots = _trusted_system_roots()
        for exe_name, display_name in _WELL_KNOWN_APPS:
            if exe_name in by_name:
                continue
            located = self._find_in_trusted_roots(exe_name, trusted_roots)
            if located is not None:
                by_name[exe_name] = InstalledAppInfo(
                    app_name=exe_name,
                    display_name=display_name,
                    executable_path=str(located),
                    source="trusted_system_dir",
                )
        return sorted(by_name.values(), key=lambda item: item.app_name)

    def discover_installed_apps(
        self,
        *,
        query: str | None,
        limit: int,
    ) -> tuple[tuple[InstalledAppInfo, ...], int]:
        all_apps = self._collect_all_apps()
        if query:
            needle = query.strip().lower()
            all_apps = [
                app
                for app in all_apps
                if needle in app.app_name.lower() or needle in app.display_name.lower()
            ]
        return tuple(all_apps[:limit]), len(all_apps)

    def resolve_executable(self, app_name: str) -> InstalledAppInfo | None:
        self._ensure_windows()
        if _is_path_specification(app_name):
            raw_path = Path(app_name.strip().strip('"')).expanduser()
            if not raw_path.is_absolute():
                raise ToolExecutionError(
                    f"Relative executable path '{app_name}' is rejected to prevent PATH spoofing."
                )
            if is_reparse_point_or_symlink(raw_path):
                raise ToolExecutionError(
                    f"Executable path '{app_name}' is a symbolic link or reparse point."
                )
            if not raw_path.is_file() or raw_path.suffix.lower() != ".exe":
                return None
            resolved = raw_path.resolve()
            return InstalledAppInfo(
                app_name=resolved.name.lower(),
                display_name=resolved.stem,
                executable_path=str(resolved),
                source="explicit_path",
            )

        variants = _app_variants(app_name)
        for app in self._collect_all_apps():
            if variants & _app_variants(app.app_name):
                return app

        trusted_roots = _trusted_system_roots()
        for candidate in sorted(variants):
            located = self._find_in_trusted_roots(candidate, trusted_roots)
            if located is not None:
                return InstalledAppInfo(
                    app_name=located.name.lower(),
                    display_name=located.stem,
                    executable_path=str(located),
                    source="trusted_system_dir",
                )
        return None

    def launch_application(
        self,
        executable_path: str,
        arguments: tuple[str, ...],
    ) -> int:
        self._ensure_windows()
        exe = Path(executable_path)
        if not exe.is_absolute() or is_reparse_point_or_symlink(exe):
            raise ToolExecutionError(
                f"Executable '{executable_path}' must be a canonical non-reparse path."
            )
        if not exe.is_file() or exe.suffix.lower() != ".exe":
            raise ToolExecutionError(f"Executable '{executable_path}' does not exist.")
        proc = subprocess.Popen(
            [str(exe.resolve()), *arguments],
            shell=False,
            close_fds=True,
        )
        return int(proc.pid)

    @classmethod
    def _window_info_for_hwnd(cls, hwnd: int) -> WindowInfo | None:
        user32 = _get_win32_user32()
        if not user32.IsWindow(hwnd):
            return None
        visible = bool(user32.IsWindowVisible(hwnd))
        length = int(user32.GetWindowTextLengthW(hwnd))
        title = ""
        if length > 0:
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()

        pid_val = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
        pid = int(pid_val.value)
        proc_name = ""
        exe_path: str | None = None
        create_time: float | None = None
        if pid > 0:
            try:
                proc = psutil.Process(pid)
                identity = cls._inspect_process_identity(proc)
                if identity is not None:
                    proc_name = identity.process_name
                    exe_path = identity.executable_path
                    create_time = identity.create_time
                else:
                    proc_name = proc.name()
            except psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess:
                proc_name = f"pid-{pid}"

        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            rect = wintypes.RECT(0, 0, 0, 0)
        return WindowInfo(
            hwnd=hwnd,
            title=title,
            pid=pid,
            process_name=proc_name,
            is_visible=visible,
            is_minimized=bool(user32.IsIconic(hwnd)),
            is_maximized=bool(user32.IsZoomed(hwnd)),
            left=int(rect.left),
            top=int(rect.top),
            width=max(0, int(rect.right - rect.left)),
            height=max(0, int(rect.bottom - rect.top)),
            executable_path=exe_path,
            create_time=create_time,
        )

    def list_windows(
        self,
        *,
        app_name: str | None,
        title_contains: str | None,
        limit: int,
    ) -> tuple[WindowInfo, ...]:
        self._ensure_windows()
        user32 = _get_win32_user32()
        if _WNDENUMPROC is None:
            raise ToolExecutionError("Win32 WNDENUMPROC callback type is unavailable.")
        hwnds: list[int] = []

        def _callback(hwnd: int, _lparam: int) -> bool:
            if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0:
                hwnds.append(int(hwnd))
            return True

        cb = _WNDENUMPROC(_callback)
        user32.EnumWindows(cb, 0)

        app_variants = _app_variants(app_name) if app_name else set()
        pinned_path = (
            _normalize_canonical_path(app_name)
            if app_name and _is_path_specification(app_name)
            else None
        )
        title_needle = title_contains.strip().lower() if title_contains else None

        results: list[WindowInfo] = []
        for hwnd in hwnds:
            info = self._window_info_for_hwnd(hwnd)
            if info is None or not info.title:
                continue
            if pinned_path is not None:
                if (
                    info.executable_path is None
                    or _normalize_canonical_path(info.executable_path) != pinned_path
                ):
                    continue
            elif app_variants and not (app_variants & _app_variants(info.process_name)):
                continue
            if title_needle and title_needle not in info.title.lower():
                continue
            results.append(info)
            if len(results) >= limit:
                break
        return tuple(results)

    def _list_top_level_hwnds_for_pids(self, target_pids: set[int]) -> list[tuple[int, int]]:
        """Return (hwnd, owner_pid) for all top-level windows belonging to target_pids."""
        user32 = _get_win32_user32()
        if _WNDENUMPROC is None:
            raise ToolExecutionError("Win32 WNDENUMPROC callback type is unavailable.")
        matched: list[tuple[int, int]] = []

        def _cb(hwnd: int, _lparam: int) -> bool:
            pid_val = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_val))
            pid = int(pid_val.value)
            if pid in target_pids:
                matched.append((int(hwnd), pid))
            return True

        cb = _WNDENUMPROC(_cb)
        user32.EnumWindows(cb, 0)
        return matched

    def activate_window(self, hwnd: int) -> WindowInfo:
        self._ensure_windows()
        user32 = _get_win32_user32()
        info = self._window_info_for_hwnd(hwnd)
        if info is None:
            raise ToolExecutionError(f"Window handle {hwnd} does not exist.")
        if info.is_minimized:
            user32.ShowWindow(hwnd, _SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
        updated = self._window_info_for_hwnd(hwnd)
        return updated or info

    def manage_window(
        self,
        hwnd: int,
        action: WindowAction,
        *,
        x: int | None,
        y: int | None,
        width: int | None,
        height: int | None,
    ) -> WindowInfo:
        self._ensure_windows()
        user32 = _get_win32_user32()
        info = self._window_info_for_hwnd(hwnd)
        if info is None:
            raise ToolExecutionError(f"Window handle {hwnd} does not exist.")

        if action == "minimize":
            user32.ShowWindow(hwnd, _SW_MINIMIZE)
        elif action == "maximize":
            user32.ShowWindow(hwnd, _SW_MAXIMIZE)
        elif action == "restore":
            user32.ShowWindow(hwnd, _SW_RESTORE)
        else:
            if x is None or y is None or width is None or height is None:
                raise ToolExecutionError("Move/resize requires x, y, width, and height.")
            user32.ShowWindow(hwnd, _SW_RESTORE)
            if not user32.MoveWindow(hwnd, int(x), int(y), int(width), int(height), True):
                err = ctypes.get_last_error()
                raise ToolExecutionError(
                    f"MoveWindow failed for handle {hwnd} (Win32 error {err})."
                )

        updated = self._window_info_for_hwnd(hwnd)
        return updated or info

    def close_application(
        self,
        app_name: str,
        *,
        force: bool,
        timeout_seconds: float,
        pid: int | None = None,
        create_time: float | None = None,
        expected_executable_path: str | None = None,
    ) -> CloseApplicationReport:
        self._ensure_windows()
        user32 = _get_win32_user32()
        variants = _app_variants(app_name)
        expected_canonical = (
            _normalize_canonical_path(expected_executable_path)
            if expected_executable_path
            else None
        )
        current_pid = os.getpid()

        verified_targets: list[tuple[psutil.Process, ProcessIdentityInfo]] = []

        if pid is not None:
            if pid == current_pid:
                raise ToolExecutionError("Refusing to close the active AURA process itself.")
            try:
                proc = psutil.Process(pid)
            except psutil.NoSuchProcess as exc:
                raise ToolExecutionError(f"Process PID {pid} is not running.") from exc
            except psutil.AccessDenied as exc:
                raise ToolExecutionError(
                    f"Process PID {pid} cannot be verified (access denied)."
                ) from exc

            ident = self._inspect_process_identity(proc)
            if ident is None:
                raise ToolExecutionError(
                    f"Process PID {pid} identity could not be verified; refusing action."
                )
            if force and create_time is None:
                raise ToolExecutionError(
                    "force=True requires both an explicit pid and original create_time."
                )
            if create_time is not None and (
                abs(ident.create_time - create_time) > _CREATE_TIME_TOLERANCE_SECONDS
            ):
                raise ToolExecutionError(
                    f"Process PID {pid} creation time mismatch (possible PID reuse)."
                )
            if not (variants & _app_variants(ident.process_name)):
                raise ToolExecutionError(
                    f"Process PID {pid} belongs to '{ident.process_name}', not '{app_name}'."
                )
            if (
                expected_canonical is not None
                and _normalize_canonical_path(ident.executable_path) != expected_canonical
            ):
                raise ToolExecutionError(
                    f"Process PID {pid} executable '{ident.executable_path}' does not match "
                    "the authorized canonical executable path."
                )
            verified_targets.append((proc, ident))
        else:
            if force:
                raise ToolExecutionError("force=True requires an explicit verified target pid.")
            for proc in psutil.process_iter(attrs=("pid", "name")):
                try:
                    raw_pid = int(proc.info.get("pid") or 0)
                    raw_name = str(proc.info.get("name") or "")
                except psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess:
                    continue
                if raw_pid <= 0 or raw_pid == current_pid:
                    continue
                if not (variants & _app_variants(raw_name)):
                    continue
                ident = self._inspect_process_identity(proc)
                if ident is None:
                    continue
                if (
                    expected_canonical is not None
                    and _normalize_canonical_path(ident.executable_path) != expected_canonical
                ):
                    continue
                verified_targets.append((proc, ident))

        if not verified_targets:
            return CloseApplicationReport()

        by_pid: dict[int, ProcessIdentityInfo] = {ident.pid: ident for _, ident in verified_targets}

        if not force:
            # Graceful close ONLY: send WM_CLOSE to verified windows, wait, NEVER terminate/kill.
            for hwnd, owner_pid in self._list_top_level_hwnds_for_pids(set(by_pid)):
                expected_ident = by_pid.get(owner_pid)
                if expected_ident is None:
                    continue
                if self._verify_live_identity(expected_ident) is None:
                    continue
                user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)

            procs = [proc for proc, _ in verified_targets]
            gone, alive = psutil.wait_procs(procs, timeout=timeout_seconds)
            closed_set = {p.pid for p in gone}
            remaining_set = {p.pid for p in alive}
            return CloseApplicationReport(
                closed_processes=tuple(by_pid[p] for p in sorted(closed_set) if p in by_pid),
                remaining_processes=tuple(by_pid[p] for p in sorted(remaining_set) if p in by_pid),
            )

        # Forced close: revalidate exact PID + create_time + canonical exe before terminating.
        target_proc, target_ident = verified_targets[0]
        live_proc = self._verify_live_identity(target_ident)
        if live_proc is None:
            raise ToolExecutionError(
                f"Target process PID {target_ident.pid} changed or exited before force-close."
            )

        try:
            live_proc.terminate()
        except psutil.NoSuchProcess:
            return CloseApplicationReport(closed_processes=(target_ident,))
        except psutil.AccessDenied as exc:
            raise ToolExecutionError(
                f"Access denied terminating process PID {target_ident.pid}."
            ) from exc

        grace = min(1.5, timeout_seconds)
        gone, alive = psutil.wait_procs([live_proc], timeout=grace)
        if gone:
            return CloseApplicationReport(closed_processes=(target_ident,))

        # Re-verify identity again before hard kill to guarantee no PID reuse race.
        still_live = self._verify_live_identity(target_ident)
        if still_live is None:
            return CloseApplicationReport(closed_processes=(target_ident,))

        try:
            still_live.kill()
        except psutil.NoSuchProcess:
            return CloseApplicationReport(closed_processes=(target_ident,))
        except psutil.AccessDenied as exc:
            raise ToolExecutionError(
                f"Access denied force-killing process PID {target_ident.pid}."
            ) from exc

        remaining_wait = max(0.25, timeout_seconds - grace)
        gone2, alive2 = psutil.wait_procs([still_live], timeout=remaining_wait)
        if gone2 and not alive2:
            return CloseApplicationReport(closed_processes=(target_ident,))
        return CloseApplicationReport(remaining_processes=(target_ident,))

    @staticmethod
    def _uia_type_label(control_type_id: int) -> str:
        mapping = {
            50000: "Button",
            50002: "CheckBox",
            50003: "ComboBox",
            50004: "Edit",
            50005: "Hyperlink",
            50006: "Image",
            50007: "ListItem",
            50008: "List",
            50009: "Menu",
            50010: "MenuBar",
            50011: "MenuItem",
            50013: "RadioButton",
            50015: "Slider",
            50018: "Tab",
            50019: "TabItem",
            50020: "Text",
            50021: "ToolBar",
            50023: "Tree",
            50024: "TreeItem",
            50025: "Custom",
            50026: "Group",
            50030: "Document",
            50032: "Window",
            50033: "Pane",
        }
        return mapping.get(int(control_type_id), f"Type_{control_type_id}")

    def _inspect_window_ui_uia(
        self,
        hwnd: int,
        *,
        max_controls: int = 40,
    ) -> tuple[list[dict[str, Any]], int] | None:
        try:
            import comtypes
            import comtypes.client
        except ImportError:
            return None

        com_init = False
        try:
            comtypes.CoInitialize()
            com_init = True
        except OSError as exc:
            logger.debug("COM already initialized on worker thread: %s", exc)

        try:
            uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=uia_mod.IUIAutomation,
            )
            root = uia.ElementFromHandle(int(hwnd))
            if root is None:
                return None
            walker = uia.ControlViewWalker
            queue: deque[tuple[Any, int]] = deque([(root, 0)])
            controls: list[dict[str, Any]] = []
            visited = 0
            total_found = 0
            max_nodes = 260
            max_depth = 6
            interesting_types = {
                50000,
                50002,
                50003,
                50004,
                50005,
                50007,
                50011,
                50013,
                50015,
                50018,
                50019,
                50024,
                50030,
            }

            while queue and visited < max_nodes:
                elem, depth = queue.popleft()
                visited += 1
                if depth > 0:
                    try:
                        name = str(elem.CurrentName or "").strip()
                        auto_id = str(elem.CurrentAutomationId or "").strip()
                        ctype = int(elem.CurrentControlType)
                        enabled = bool(elem.CurrentIsEnabled)
                        offscreen = bool(elem.CurrentIsOffscreen)
                        is_password = bool(elem.CurrentIsPassword)
                        rect_obj = elem.CurrentBoundingRectangle
                        rect = (
                            int(rect_obj.left),
                            int(rect_obj.top),
                            int(rect_obj.right),
                            int(rect_obj.bottom),
                        )
                    except Exception as exc:
                        logger.debug("Skipping unreadable UIA element: %s", exc)
                        continue

                    if (
                        not offscreen
                        and (name or auto_id)
                        and (ctype in interesting_types or bool(name))
                    ):
                        total_found += 1
                        if len(controls) < max_controls:
                            val_preview = ""
                            if not is_password and ctype in {50003, 50004, 50030}:
                                try:
                                    pat_unk = elem.GetCurrentPattern(10002)
                                    if pat_unk:
                                        val_pat = pat_unk.QueryInterface(
                                            uia_mod.IUIAutomationValuePattern
                                        )
                                        val_preview = str(val_pat.CurrentValue or "")[:100]
                                except Exception as exc:
                                    logger.debug("UIA ValuePattern unavailable: %s", exc)
                            controls.append(
                                {
                                    "index": len(controls) + 1,
                                    "name": name[:160],
                                    "control_type": self._uia_type_label(ctype),
                                    "automation_id": auto_id[:120],
                                    "enabled": enabled,
                                    "offscreen": offscreen,
                                    "rect": rect,
                                    "value_preview": val_preview,
                                }
                            )

                if depth < max_depth:
                    try:
                        child = walker.GetFirstChildElement(elem)
                    except Exception as exc:
                        logger.debug("UIA GetFirstChildElement failed: %s", exc)
                        child = None
                    sibling_budget = 0
                    while child is not None and sibling_budget < 60:
                        queue.append((child, depth + 1))
                        sibling_budget += 1
                        try:
                            child = walker.GetNextSiblingElement(child)
                        except Exception as exc:
                            logger.debug("UIA GetNextSiblingElement failed: %s", exc)
                            break
            return controls, total_found
        except Exception as exc:
            logger.debug("UIA window inspection unavailable for hwnd %s: %s", hwnd, exc)
            return None
        finally:
            if com_init:
                try:
                    comtypes.CoUninitialize()
                except Exception as exc:
                    logger.debug("COM CoUninitialize ignored: %s", exc)

    def _interact_ui_control_uia(
        self,
        hwnd: int,
        *,
        control_name: str,
        action: UIControlAction,
        text: str | None,
    ) -> tuple[bool, str | None] | None:
        try:
            import comtypes
            import comtypes.client
        except ImportError:
            return None

        needle = control_name.strip().lower()
        com_init = False
        try:
            comtypes.CoInitialize()
            com_init = True
        except OSError as exc:
            logger.debug("COM already initialized on worker thread: %s", exc)

        try:
            uia_mod = comtypes.client.GetModule("UIAutomationCore.dll")
            uia = comtypes.client.CreateObject(
                "{ff48dba4-60ef-4201-aa87-54103eef594e}",
                interface=uia_mod.IUIAutomation,
            )
            root = uia.ElementFromHandle(int(hwnd))
            if root is None:
                return None
            walker = uia.ControlViewWalker
            queue: deque[tuple[Any, int]] = deque([(root, 0)])
            visited = 0
            best_partial: Any = None
            target: Any = None

            while queue and visited < 300:
                elem, depth = queue.popleft()
                visited += 1
                if depth > 0:
                    try:
                        ename = str(elem.CurrentName or "").strip().lower()
                        eauto = str(elem.CurrentAutomationId or "").strip().lower()
                    except Exception as exc:
                        logger.debug("Skipping unreadable UIA candidate: %s", exc)
                        continue
                    if needle == ename or (eauto and needle == eauto):
                        target = elem
                        break
                    if best_partial is None and (needle in ename or (eauto and needle in eauto)):
                        best_partial = elem

                if depth < 6:
                    try:
                        child = walker.GetFirstChildElement(elem)
                    except Exception as exc:
                        logger.debug("UIA child traversal error: %s", exc)
                        child = None
                    sibs = 0
                    while child is not None and sibs < 60:
                        queue.append((child, depth + 1))
                        sibs += 1
                        try:
                            child = walker.GetNextSiblingElement(child)
                        except Exception as exc:
                            logger.debug("UIA sibling traversal error: %s", exc)
                            break

            chosen = target or best_partial
            if chosen is None:
                return None

            if action == "focus":
                chosen.SetFocus()
                return True, None
            if action == "click":
                for pat_id, iface_name, method_name in (
                    (10000, "IUIAutomationInvokePattern", "Invoke"),
                    (10015, "IUIAutomationTogglePattern", "Toggle"),
                    (10010, "IUIAutomationSelectionItemPattern", "Select"),
                ):
                    try:
                        pat_unk = chosen.GetCurrentPattern(pat_id)
                        if pat_unk:
                            pat = pat_unk.QueryInterface(getattr(uia_mod, iface_name))
                            getattr(pat, method_name)()
                            return True, None
                    except Exception as exc:
                        logger.debug("UIA pattern %s unavailable: %s", iface_name, exc)
                chosen.SetFocus()
                return True, None
            if action == "set_text":
                if text is None:
                    raise ToolExecutionError("Action set_text requires a non-null text value.")
                try:
                    pat_unk = chosen.GetCurrentPattern(10002)
                    if pat_unk:
                        val_pat = pat_unk.QueryInterface(uia_mod.IUIAutomationValuePattern)
                        val_pat.SetValue(text)
                        return True, text
                except Exception as exc:
                    logger.debug("UIA ValuePattern.SetValue failed: %s", exc)
                    return None
                return None

            # read_text
            if bool(chosen.CurrentIsPassword):
                return True, "[REDACTED_PASSWORD]"
            try:
                pat_unk = chosen.GetCurrentPattern(10002)
                if pat_unk:
                    val_pat = pat_unk.QueryInterface(uia_mod.IUIAutomationValuePattern)
                    return True, str(val_pat.CurrentValue or "")
            except Exception as exc:
                logger.debug("UIA ValuePattern read fallback to CurrentName: %s", exc)
            return True, str(chosen.CurrentName or "")
        except ToolExecutionError:
            raise
        except Exception as exc:
            logger.debug("UIA interact_ui_control fallback to Win32: %s", exc)
            return None
        finally:
            if com_init:
                try:
                    comtypes.CoUninitialize()
                except Exception as exc:
                    logger.debug("COM CoUninitialize ignored: %s", exc)

    def inspect_window_ui(
        self,
        hwnd: int,
        *,
        max_controls: int = 40,
    ) -> tuple[str, tuple[dict[str, Any], ...], int]:
        """Inspect visible controls of a window using UI Automation with Win32 fallback."""
        self._ensure_windows()
        limit = max(1, min(int(max_controls), 80))
        uia_result = self._inspect_window_ui_uia(hwnd, max_controls=limit)
        if uia_result is not None and uia_result[0]:
            controls, total = uia_result
            return "uia", tuple(controls), total

        user32 = _get_win32_user32()
        if _WNDENUMPROC is None:
            return "win32", (), 0
        collected: list[dict[str, Any]] = []
        total_found = 0

        def _enum_cb(child_hwnd: int, _lparam: int) -> bool:
            nonlocal total_found
            length = int(user32.GetWindowTextLengthW(child_hwnd))
            label = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(child_hwnd, buf, length + 1)
                label = buf.value.strip()
            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(child_hwnd, cls_buf, 128)
            cls_name = cls_buf.value.strip()
            if label or cls_name:
                total_found += 1
                if len(collected) < limit:
                    collected.append(
                        {
                            "index": len(collected) + 1,
                            "name": label[:160],
                            "control_type": cls_name[:80] or "Win32Control",
                            "automation_id": "",
                            "enabled": True,
                            "offscreen": False,
                            "rect": (0, 0, 0, 0),
                            "value_preview": "",
                        }
                    )
            return True

        cb = _WNDENUMPROC(_enum_cb)
        user32.EnumChildWindows(hwnd, cb, 0)
        return "win32", tuple(collected), total_found

    def interact_ui_control(
        self,
        hwnd: int,
        *,
        control_name: str,
        action: UIControlAction,
        text: str | None,
    ) -> tuple[bool, str | None]:
        self._ensure_windows()
        uia_outcome = self._interact_ui_control_uia(
            hwnd,
            control_name=control_name,
            action=action,
            text=text,
        )
        if uia_outcome is not None:
            return uia_outcome
        user32 = _get_win32_user32()
        if _WNDENUMPROC is None:
            raise ToolExecutionError("Win32 WNDENUMPROC callback type is unavailable.")
        needle = control_name.strip().lower()
        found_child: list[int] = []

        def _child_cb(child_hwnd: int, _lparam: int) -> bool:
            length = int(user32.GetWindowTextLengthW(child_hwnd))
            label = ""
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(child_hwnd, buf, length + 1)
                label = buf.value.strip()
            cls_buf = ctypes.create_unicode_buffer(128)
            user32.GetClassNameW(child_hwnd, cls_buf, 128)
            cls_name = cls_buf.value.strip()
            if needle in label.lower() or needle == cls_name.lower():
                found_child.append(int(child_hwnd))
                return False
            return True

        cb = _WNDENUMPROC(_child_cb)
        user32.EnumChildWindows(hwnd, cb, 0)
        if not found_child:
            raise ToolExecutionError(
                f"UI control '{control_name}' was not found inside window {hwnd}."
            )

        target = found_child[0]
        if action == "click":
            self._send_message_bounded(user32, target, _BM_CLICK, 0, 0)
            return True, None
        if action == "focus":
            user32.SetFocus(target)
            return True, None
        if action == "set_text":
            if text is None:
                raise ToolExecutionError("Action set_text requires a non-null text value.")
            text_buf = ctypes.create_unicode_buffer(text)
            self._send_message_bounded(user32, target, _WM_SETTEXT, 0, ctypes.addressof(text_buf))
            return True, text

        length = self._send_message_bounded(user32, target, _WM_GETTEXTLENGTH, 0, 0)
        if length <= 0:
            return True, ""
        buf = ctypes.create_unicode_buffer(length + 1)
        self._send_message_bounded(user32, target, _WM_GETTEXT, length + 1, ctypes.addressof(buf))
        return True, buf.value

    @staticmethod
    def _send_message_bounded(
        user32: ctypes.WinDLL,
        hwnd: int,
        msg: int,
        wparam: int,
        lparam: int,
        *,
        timeout_ms: int = 2000,
    ) -> int:
        """Send a Win32 window message with SMTO_ABORTIFHUNG | SMTO_BLOCK timeout."""
        smto_flags = 0x0001 | 0x0002
        result_out = _LRESULT(0)
        ctypes.set_last_error(0)
        ok = user32.SendMessageTimeoutW(
            hwnd, msg, wparam, lparam, smto_flags, timeout_ms, ctypes.byref(result_out)
        )
        if not ok:
            win_err = int(ctypes.get_last_error())
            raise ToolExecutionError(
                f"Target window {hwnd} was unresponsive or SendMessageTimeoutW timed out "
                f"after {timeout_ms}ms (winerror={win_err}); UI outcome is unknown."
            )
        return int(result_out.value)


def _verify_window_identity(
    window: WindowInfo,
    guard: _AppBoundaryGuard,
    *,
    app_name: str,
    expected_executable_path: str | None,
) -> None:
    """Enforce verified process identity, canonical exe, and boundaries on a window."""
    if window.pid <= 0 or not window.process_name.strip():
        raise ToolExecutionError(f"Window handle {window.hwnd} has an unverifiable owning process.")
    if not window.executable_path or window.create_time is None or window.create_time <= 0.0:
        raise ToolExecutionError(
            f"Window handle {window.hwnd} ({window.process_name}) executable or creation "
            "identity could not be verified; refusing action."
        )
    guard.ensure_allowed(window.process_name, label="Owning window process")
    guard.ensure_executable_allowed(window.executable_path, label="Owning window executable")
    if not (_app_variants(app_name) & _app_variants(window.process_name)):
        raise ToolExecutionError(
            f"Window {window.hwnd} belongs to '{window.process_name}', not '{app_name}'."
        )
    if expected_executable_path is not None and _normalize_canonical_path(
        window.executable_path
    ) != _normalize_canonical_path(expected_executable_path):
        raise ToolExecutionError(
            f"Window {window.hwnd} executable '{window.executable_path}' does not match "
            "the authorized canonical executable path."
        )


def _resolve_expected_executable_path(
    backend: WindowsAppBackend,
    guard: _AppBoundaryGuard,
    app_name: str,
) -> str | None:
    """Resolve the canonical executable path required for app_name when available."""
    pinned = guard.matching_pinned_path(app_name)
    if pinned is not None:
        return pinned
    if _is_path_specification(app_name):
        return _normalize_canonical_path(app_name)
    resolved = backend.resolve_executable(app_name)
    if resolved is not None and resolved.executable_path:
        return resolved.executable_path
    return None


def _resolve_authorized_window(
    backend: WindowsAppBackend,
    guard: _AppBoundaryGuard,
    *,
    app_name: str,
    title_contains: str | None,
    hwnd: int | None,
) -> WindowInfo:
    """Resolve target window and verify its owning process passes app boundaries."""
    guard.ensure_allowed(app_name)
    expected_exe = _resolve_expected_executable_path(backend, guard, app_name)

    if hwnd is not None:
        all_windows = backend.list_windows(
            app_name=None,
            title_contains=None,
            limit=200,
        )
        matched = next((w for w in all_windows if w.hwnd == hwnd), None)
        if matched is None:
            raise ToolExecutionError(f"Window handle {hwnd} was not found.")
        _verify_window_identity(
            matched,
            guard,
            app_name=app_name,
            expected_executable_path=expected_exe,
        )
        return matched

    windows = backend.list_windows(
        app_name=app_name,
        title_contains=title_contains,
        limit=10,
    )
    if not windows:
        raise ToolExecutionError(f"No open window matched application '{app_name}'.")
    chosen = windows[0]
    _verify_window_identity(
        chosen,
        guard,
        app_name=app_name,
        expected_executable_path=expected_exe,
    )
    return chosen


class DiscoverInstalledAppsTool(BaseTool[DiscoverInstalledAppsInput, DiscoverInstalledAppsOutput]):
    """Discover supported installed Windows applications."""

    def __init__(self, backend: WindowsAppBackend | None = None) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._metadata = ToolMetadata(
            name="discover_installed_apps",
            description="Discover supported installed Windows applications.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[DiscoverInstalledAppsInput]:
        return DiscoverInstalledAppsInput

    @property
    def output_model(self) -> type[DiscoverInstalledAppsOutput]:
        return DiscoverInstalledAppsOutput

    def _run_sync(
        self,
        params: DiscoverInstalledAppsInput,
    ) -> DiscoverInstalledAppsOutput:
        apps, total = self._backend.discover_installed_apps(
            query=params.query,
            limit=params.limit,
        )
        return DiscoverInstalledAppsOutput(
            apps=apps,
            total_found=total,
            returned_count=len(apps),
        )

    async def execute(
        self,
        params: DiscoverInstalledAppsInput,
    ) -> DiscoverInstalledAppsOutput:
        return await asyncio.to_thread(self._run_sync, params)


class LaunchApplicationTool(BaseTool[LaunchApplicationInput, LaunchApplicationOutput]):
    """Launch an allowlisted Windows application with shell=False."""

    def __init__(
        self,
        *,
        allowed_applications: Collection[str] = (),
        protected_processes: Collection[str] = _DEFAULT_PROTECTED_PROCESSES,
        backend: WindowsAppBackend | None = None,
        allow_unrestricted_applications: bool = False,
    ) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._guard = _AppBoundaryGuard(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            allow_unrestricted_applications=allow_unrestricted_applications,
        )
        self._metadata = ToolMetadata(
            name="launch_application",
            description=(
                "Launch an allowlisted Windows application safely without shell execution."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[LaunchApplicationInput]:
        return LaunchApplicationInput

    @property
    def output_model(self) -> type[LaunchApplicationOutput]:
        return LaunchApplicationOutput

    def _run_sync(self, params: LaunchApplicationInput) -> LaunchApplicationOutput:
        self._guard.ensure_allowed(params.app_name)
        for arg in params.arguments:
            if len(arg) > 500 or "\x00" in arg:
                raise ToolExecutionError("Invalid application launch argument.")

        pinned = self._guard.matching_pinned_path(params.app_name)
        lookup_target = pinned if pinned is not None else params.app_name
        resolved = self._backend.resolve_executable(lookup_target)
        if resolved is None:
            raise ToolExecutionError(f"Installed executable for '{params.app_name}' was not found.")
        self._guard.ensure_allowed(resolved.app_name)
        self._guard.ensure_executable_allowed(resolved.executable_path)
        pid = self._backend.launch_application(
            resolved.executable_path,
            params.arguments,
        )
        return LaunchApplicationOutput(
            app_name=resolved.app_name,
            executable_path=resolved.executable_path,
            pid=pid,
            launched=True,
        )

    async def execute(self, params: LaunchApplicationInput) -> LaunchApplicationOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ListWindowsTool(BaseTool[ListWindowsInput, ListWindowsOutput]):
    """List currently open visible desktop windows."""

    def __init__(self, backend: WindowsAppBackend | None = None) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._metadata = ToolMetadata(
            name="list_windows",
            description="List visible desktop windows with titles, handles, and processes.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ListWindowsInput]:
        return ListWindowsInput

    @property
    def output_model(self) -> type[ListWindowsOutput]:
        return ListWindowsOutput

    def _run_sync(self, params: ListWindowsInput) -> ListWindowsOutput:
        windows = self._backend.list_windows(
            app_name=params.app_name,
            title_contains=params.title_contains,
            limit=params.limit,
        )
        return ListWindowsOutput(windows=windows, returned_count=len(windows))

    async def execute(self, params: ListWindowsInput) -> ListWindowsOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ActivateWindowTool(BaseTool[ActivateWindowInput, ActivateWindowOutput]):
    """Bring an allowlisted application's window to the foreground."""

    def __init__(
        self,
        *,
        allowed_applications: Collection[str] = (),
        protected_processes: Collection[str] = _DEFAULT_PROTECTED_PROCESSES,
        backend: WindowsAppBackend | None = None,
        allow_unrestricted_applications: bool = False,
    ) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._guard = _AppBoundaryGuard(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            allow_unrestricted_applications=allow_unrestricted_applications,
        )
        self._metadata = ToolMetadata(
            name="activate_window",
            description="Activate and focus an allowlisted application's desktop window.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ActivateWindowInput]:
        return ActivateWindowInput

    @property
    def output_model(self) -> type[ActivateWindowOutput]:
        return ActivateWindowOutput

    def _run_sync(self, params: ActivateWindowInput) -> ActivateWindowOutput:
        target = _resolve_authorized_window(
            self._backend,
            self._guard,
            app_name=params.app_name,
            title_contains=params.title_contains,
            hwnd=params.hwnd,
        )
        activated = self._backend.activate_window(target.hwnd)
        return ActivateWindowOutput(window=activated, activated=True)

    async def execute(self, params: ActivateWindowInput) -> ActivateWindowOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageWindowTool(BaseTool[ManageWindowInput, ManageWindowOutput]):
    """Minimize, maximize, restore, or move/resize an allowlisted window."""

    def __init__(
        self,
        *,
        allowed_applications: Collection[str] = (),
        protected_processes: Collection[str] = _DEFAULT_PROTECTED_PROCESSES,
        backend: WindowsAppBackend | None = None,
        allow_unrestricted_applications: bool = False,
    ) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._guard = _AppBoundaryGuard(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            allow_unrestricted_applications=allow_unrestricted_applications,
        )
        self._metadata = ToolMetadata(
            name="manage_window",
            description=("Minimize, maximize, restore, or move/resize an allowlisted window."),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageWindowInput]:
        return ManageWindowInput

    @property
    def output_model(self) -> type[ManageWindowOutput]:
        return ManageWindowOutput

    def _run_sync(self, params: ManageWindowInput) -> ManageWindowOutput:
        if params.action == "move_resize":
            if (
                params.x is None
                or params.y is None
                or params.width is None
                or params.height is None
            ):
                raise ToolExecutionError(
                    "move_resize requires x, y, width, and height coordinates."
                )

        target = _resolve_authorized_window(
            self._backend,
            self._guard,
            app_name=params.app_name,
            title_contains=params.title_contains,
            hwnd=params.hwnd,
        )
        updated = self._backend.manage_window(
            target.hwnd,
            params.action,
            x=params.x,
            y=params.y,
            width=params.width,
            height=params.height,
        )
        return ManageWindowOutput(window=updated, action=params.action, applied=True)

    async def execute(self, params: ManageWindowInput) -> ManageWindowOutput:
        return await asyncio.to_thread(self._run_sync, params)


class CloseApplicationTool(BaseTool[CloseApplicationInput, CloseApplicationOutput]):
    """Close running instances of an allowlisted application safely under policy."""

    def __init__(
        self,
        *,
        allowed_applications: Collection[str] = (),
        protected_processes: Collection[str] = _DEFAULT_PROTECTED_PROCESSES,
        backend: WindowsAppBackend | None = None,
        allow_unrestricted_applications: bool = False,
    ) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._guard = _AppBoundaryGuard(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            allow_unrestricted_applications=allow_unrestricted_applications,
        )
        self._metadata = ToolMetadata(
            name="close_application",
            description=(
                "Gracefully close an allowlisted application via WM_CLOSE, or force-close "
                "a verified PID/create_time target when explicitly approved."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CloseApplicationInput]:
        return CloseApplicationInput

    @property
    def output_model(self) -> type[CloseApplicationOutput]:
        return CloseApplicationOutput

    def _run_sync(self, params: CloseApplicationInput) -> CloseApplicationOutput:
        self._guard.ensure_allowed(params.app_name)
        if params.force and (params.pid is None or params.create_time is None):
            raise ToolExecutionError(
                "force=True requires both an explicit verified target pid and create_time."
            )

        expected_exe = _resolve_expected_executable_path(
            self._backend,
            self._guard,
            params.app_name,
        )
        if expected_exe is not None:
            self._guard.ensure_executable_allowed(expected_exe)

        outcome = self._backend.close_application(
            params.app_name,
            force=params.force,
            timeout_seconds=params.timeout_seconds,
            pid=params.pid,
            create_time=params.create_time,
            expected_executable_path=expected_exe,
        )
        if isinstance(outcome, CloseApplicationReport):
            closed_pids = tuple(p.pid for p in outcome.closed_processes)
            remaining_pids = tuple(p.pid for p in outcome.remaining_processes)
            closed_procs = outcome.closed_processes
            remaining_procs = outcome.remaining_processes
        else:
            closed_pids = tuple(int(p) for p in outcome)
            remaining_pids = ()
            closed_procs = ()
            remaining_procs = ()

        return CloseApplicationOutput(
            app_name=_normalize_app_name(params.app_name),
            closed_pids=closed_pids,
            closed_count=len(closed_pids),
            remaining_pids=remaining_pids,
            remaining_count=len(remaining_pids),
            forced=params.force,
            closed_processes=closed_procs,
            remaining_processes=remaining_procs,
        )

    async def execute(self, params: CloseApplicationInput) -> CloseApplicationOutput:
        return await asyncio.to_thread(self._run_sync, params)


class InteractUIControlTool(BaseTool[InteractUIControlInput, InteractUIControlOutput]):
    """Interact with a supported Win32 child control inside an allowlisted window."""

    def __init__(
        self,
        *,
        allowed_applications: Collection[str] = (),
        protected_processes: Collection[str] = _DEFAULT_PROTECTED_PROCESSES,
        backend: WindowsAppBackend | None = None,
        allow_unrestricted_applications: bool = False,
    ) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._guard = _AppBoundaryGuard(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            allow_unrestricted_applications=allow_unrestricted_applications,
        )
        self._metadata = ToolMetadata(
            name="interact_ui_control",
            description=(
                "Click, focus, read, or set text on a supported UI control inside "
                "an allowlisted window."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[InteractUIControlInput]:
        return InteractUIControlInput

    @property
    def output_model(self) -> type[InteractUIControlOutput]:
        return InteractUIControlOutput

    def _run_sync(self, params: InteractUIControlInput) -> InteractUIControlOutput:
        if params.action == "set_text" and params.text is None:
            raise ToolExecutionError("set_text action requires a non-null text value.")

        target = _resolve_authorized_window(
            self._backend,
            self._guard,
            app_name=params.app_name,
            title_contains=params.title_contains,
            hwnd=params.hwnd,
        )
        ok, observed = self._backend.interact_ui_control(
            target.hwnd,
            control_name=params.control_name,
            action=params.action,
            text=params.text,
        )
        return InteractUIControlOutput(
            app_name=target.process_name,
            window_title=target.title,
            control_name=params.control_name,
            action=params.action,
            succeeded=ok,
            observed_text=observed,
        )

    async def execute(self, params: InteractUIControlInput) -> InteractUIControlOutput:
        return await asyncio.to_thread(self._run_sync, params)


class InspectWindowUITool(BaseTool[InspectWindowUIInput, InspectWindowUIOutput]):
    """Inspect interactive UI controls inside a target or active foreground desktop window."""

    def __init__(self, backend: WindowsAppBackend | None = None) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._metadata = ToolMetadata(
            name="inspect_window_ui",
            description=(
                "Inspect interactive UI controls (buttons, text fields, tabs, menu items) "
                "of a desktop application window or the current active foreground window."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=15.0,
            max_output_chars=16000,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[InspectWindowUIInput]:
        return InspectWindowUIInput

    @property
    def output_model(self) -> type[InspectWindowUIOutput]:
        return InspectWindowUIOutput

    def _run_sync(self, params: InspectWindowUIInput) -> InspectWindowUIOutput:
        windows = self._backend.list_windows(
            app_name=params.app_name,
            title_contains=params.title_contains,
            limit=50,
        )
        target: WindowInfo | None = None
        if params.hwnd is not None:
            for win in windows:
                if win.hwnd == params.hwnd:
                    target = win
                    break
            if target is None:
                target = WindowInfo(
                    hwnd=params.hwnd,
                    pid=0,
                    process_name=params.app_name or "unknown",
                    title=params.title_contains or "",
                    is_visible=True,
                    is_minimized=False,
                    is_maximized=False,
                    left=0,
                    top=0,
                    width=0,
                    height=0,
                )
        else:
            if (
                sys.platform == "win32"
                and params.app_name is None
                and params.title_contains is None
            ):
                try:
                    fg_hwnd = int(_get_win32_user32().GetForegroundWindow())
                    for win in windows:
                        if win.hwnd == fg_hwnd:
                            target = win
                            break
                except Exception as exc:
                    logger.debug("GetForegroundWindow lookup skipped: %s", exc)
            if target is None and windows:
                target = windows[0]

        if target is None:
            raise ToolExecutionError("No matching desktop window found to inspect.")

        inspect_fn = getattr(self._backend, "inspect_window_ui", None)
        if not callable(inspect_fn):
            raise ToolExecutionError("Active WindowsAppBackend does not support inspect_window_ui.")
        mode, raw_controls, total_found = inspect_fn(
            target.hwnd,
            max_controls=params.max_controls,
        )
        controls = [UIControlSnapshot.model_validate(item) for item in raw_controls]
        return InspectWindowUIOutput(
            hwnd=target.hwnd,
            app_name=target.process_name,
            window_title=target.title,
            backend_mode=str(mode),
            controls=controls,
            total_found=int(total_found),
            truncated=int(total_found) > len(controls),
        )

    async def execute(self, params: InspectWindowUIInput) -> InspectWindowUIOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_windows_app_tools(
    *,
    allowed_applications: Collection[str] = (),
    protected_processes: Collection[str] = _DEFAULT_PROTECTED_PROCESSES,
    backend: WindowsAppBackend | None = None,
    allow_unrestricted_applications: bool = False,
) -> tuple[BaseTool, ...]:
    """Instantiate all 7 Windows application, window, and UI control tools."""
    resolved = backend or Win32ApplicationBackend()
    return (
        DiscoverInstalledAppsTool(resolved),
        LaunchApplicationTool(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            backend=resolved,
            allow_unrestricted_applications=allow_unrestricted_applications,
        ),
        ListWindowsTool(resolved),
        InspectWindowUITool(resolved),
        ActivateWindowTool(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            backend=resolved,
            allow_unrestricted_applications=allow_unrestricted_applications,
        ),
        ManageWindowTool(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            backend=resolved,
            allow_unrestricted_applications=allow_unrestricted_applications,
        ),
        CloseApplicationTool(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            backend=resolved,
            allow_unrestricted_applications=allow_unrestricted_applications,
        ),
        InteractUIControlTool(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            backend=resolved,
            allow_unrestricted_applications=allow_unrestricted_applications,
        ),
    )
