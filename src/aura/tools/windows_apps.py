"""Controlled Windows application, window, and UI control management tools."""

import asyncio
import ctypes
import shutil
import subprocess
import sys
from collections.abc import Collection
from ctypes import wintypes
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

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

WindowAction = Literal["minimize", "maximize", "restore", "move_resize"]
UIControlAction = Literal["click", "focus", "set_text", "read_text"]


def _normalize_app_name(raw: str) -> str:
    cleaned = raw.strip().replace("\\", "/")
    return cleaned.rsplit("/", maxsplit=1)[-1].strip().lower()


def _app_variants(raw: str) -> set[str]:
    base = _normalize_app_name(raw)
    if not base:
        return set()
    if base.endswith(".exe"):
        return {base, base[:-4]}
    return {base, f"{base}.exe"}


class _AppBoundaryGuard:
    """Defense-in-depth validator mirroring PolicyEngine process/app boundaries."""

    def __init__(
        self,
        allowed_applications: Collection[str] = (),
        protected_processes: Collection[str] = _DEFAULT_PROTECTED_PROCESSES,
    ) -> None:
        self._allowed = frozenset(
            norm for item in allowed_applications if (norm := _normalize_app_name(item))
        )
        self._protected = frozenset(
            norm for item in protected_processes if (norm := _normalize_app_name(item))
        )

    def is_protected(self, app_or_process: str) -> bool:
        variants = _app_variants(app_or_process)
        if not variants:
            return False
        return any(bool(variants & _app_variants(p)) for p in self._protected)

    def is_allowed(self, app_or_process: str) -> bool:
        if not self._allowed or self.is_protected(app_or_process):
            return False
        variants = _app_variants(app_or_process)
        if not variants:
            return False
        return any(bool(variants & _app_variants(a)) for a in self._allowed)

    def ensure_allowed(self, app_or_process: str, *, label: str = "Application") -> None:
        if self.is_protected(app_or_process):
            raise ToolExecutionError(
                f"{label} '{app_or_process}' is a protected OS process and cannot be modified."
            )
        if not self.is_allowed(app_or_process):
            raise ToolExecutionError(
                f"{label} '{app_or_process}' is not in the configured allowed_applications list."
            )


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

    app_name: str = Field(min_length=1, max_length=120)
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


class ListWindowsInput(StrictToolModel):
    """Filter open visible desktop windows by process name or title."""

    app_name: str | None = Field(default=None, max_length=120)
    title_contains: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=50, ge=1, le=200)


class ListWindowsOutput(StrictToolModel):
    """Open desktop windows matching the optional filter."""

    windows: tuple[WindowInfo, ...]
    returned_count: int = Field(ge=0)


class ActivateWindowInput(StrictToolModel):
    """Bring a supported application's window to the foreground."""

    app_name: str = Field(min_length=1, max_length=120)
    title_contains: str | None = Field(default=None, max_length=200)
    hwnd: int | None = Field(default=None, ge=1)


class ActivateWindowOutput(StrictToolModel):
    """Result of activating a target application window."""

    window: WindowInfo
    activated: bool


class ManageWindowInput(StrictToolModel):
    """Minimize, maximize, restore, or move/resize an allowlisted window."""

    app_name: str = Field(min_length=1, max_length=120)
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

    app_name: str = Field(min_length=1, max_length=120)
    force: bool = False
    timeout_seconds: float = Field(default=5.0, gt=0.0, le=30.0)


class CloseApplicationOutput(StrictToolModel):
    """Summary of processes closed for an allowlisted application."""

    app_name: str
    closed_pids: tuple[int, ...]
    closed_count: int = Field(ge=0)
    forced: bool


class InteractUIControlInput(StrictToolModel):
    """Interact with a named Win32 UI control inside an allowlisted window."""

    app_name: str = Field(min_length=1, max_length=120)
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
    ) -> tuple[int, ...]: ...

    def interact_ui_control(
        self,
        hwnd: int,
        *,
        control_name: str,
        action: UIControlAction,
        text: str | None,
    ) -> tuple[bool, str | None]: ...


class Win32ApplicationBackend:
    """Native Windows backend using winreg, ctypes user32, subprocess, and psutil."""

    @staticmethod
    def _ensure_windows() -> None:
        if sys.platform != "win32":
            raise ToolExecutionError(
                "Win32ApplicationBackend requires Microsoft Windows."
            )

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
                    exe_str = str(raw_val).strip().strip('"')
                    if not exe_str:
                        continue
                    exe_path = Path(exe_str)
                    if exe_path.is_file():
                        found.append(
                            InstalledAppInfo(
                                app_name=sub_name.lower(),
                                display_name=exe_path.stem,
                                executable_path=str(exe_path.resolve()),
                                source=f"registry:{hive_name}",
                            )
                        )
        return found

    def _collect_all_apps(self) -> list[InstalledAppInfo]:
        self._ensure_windows()
        by_name: dict[str, InstalledAppInfo] = {}
        for info in self._collect_registry_apps():
            by_name.setdefault(info.app_name, info)

        for exe_name, display_name in _WELL_KNOWN_APPS:
            if exe_name in by_name:
                continue
            located = shutil.which(exe_name)
            if located:
                resolved = str(Path(located).resolve())
                by_name[exe_name] = InstalledAppInfo(
                    app_name=exe_name,
                    display_name=display_name,
                    executable_path=resolved,
                    source="system_path",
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
        variants = _app_variants(app_name)
        for app in self._collect_all_apps():
            if variants & _app_variants(app.app_name):
                return app
        for candidate in sorted(variants):
            located = shutil.which(candidate)
            if located:
                resolved = Path(located).resolve()
                return InstalledAppInfo(
                    app_name=resolved.name.lower(),
                    display_name=resolved.stem,
                    executable_path=str(resolved),
                    source="system_path",
                )
        return None

    def launch_application(
        self,
        executable_path: str,
        arguments: tuple[str, ...],
    ) -> int:
        self._ensure_windows()
        exe = Path(executable_path)
        if not exe.is_file():
            raise ToolExecutionError(f"Executable '{executable_path}' does not exist.")
        proc = subprocess.Popen(
            [str(exe), *arguments],
            shell=False,
            close_fds=True,
        )
        return int(proc.pid)

    @staticmethod
    def _window_info_for_hwnd(hwnd: int) -> WindowInfo | None:
        user32 = ctypes.windll.user32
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
        if pid > 0:
            try:
                proc_name = psutil.Process(pid).name()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                proc_name = f"pid-{pid}"

        rect = wintypes.RECT()
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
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
        )

    def list_windows(
        self,
        *,
        app_name: str | None,
        title_contains: str | None,
        limit: int,
    ) -> tuple[WindowInfo, ...]:
        self._ensure_windows()
        user32 = ctypes.windll.user32
        hwnds: list[int] = []

        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _callback(hwnd: int, _lparam: int) -> bool:
            if user32.IsWindowVisible(hwnd) and user32.GetWindowTextLengthW(hwnd) > 0:
                hwnds.append(int(hwnd))
            return True

        user32.EnumWindows(enum_proc(_callback), 0)

        app_variants = _app_variants(app_name) if app_name else set()
        title_needle = title_contains.strip().lower() if title_contains else None

        results: list[WindowInfo] = []
        for hwnd in hwnds:
            info = self._window_info_for_hwnd(hwnd)
            if info is None or not info.title:
                continue
            if app_variants and not (app_variants & _app_variants(info.process_name)):
                continue
            if title_needle and title_needle not in info.title.lower():
                continue
            results.append(info)
            if len(results) >= limit:
                break
        return tuple(results)

    def activate_window(self, hwnd: int) -> WindowInfo:
        self._ensure_windows()
        user32 = ctypes.windll.user32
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
        user32 = ctypes.windll.user32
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
            assert x is not None and y is not None
            assert width is not None and height is not None
            user32.ShowWindow(hwnd, _SW_RESTORE)
            user32.MoveWindow(hwnd, int(x), int(y), int(width), int(height), True)

        updated = self._window_info_for_hwnd(hwnd)
        return updated or info

    def close_application(
        self,
        app_name: str,
        *,
        force: bool,
        timeout_seconds: float,
    ) -> tuple[int, ...]:
        self._ensure_windows()
        user32 = ctypes.windll.user32
        variants = _app_variants(app_name)

        matched: list[psutil.Process] = []
        for proc in psutil.process_iter(attrs=("pid", "name")):
            try:
                name = str(proc.info.get("name") or "")
                if variants & _app_variants(name):
                    matched.append(proc)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if not matched:
            return ()

        # Attempt graceful window close before terminate/kill.
        for win in self.list_windows(app_name=app_name, title_contains=None, limit=50):
            user32.PostMessageW(win.hwnd, _WM_CLOSE, 0, 0)

        gone, alive = psutil.wait_procs(matched, timeout=min(1.5, timeout_seconds))
        closed_pids = [p.pid for p in gone]

        for proc in alive:
            try:
                if force:
                    proc.kill()
                else:
                    proc.terminate()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        if alive:
            gone2, _ = psutil.wait_procs(alive, timeout=max(0.5, timeout_seconds - 1.5))
            closed_pids.extend(p.pid for p in gone2)

        return tuple(sorted(set(closed_pids)))

    def interact_ui_control(
        self,
        hwnd: int,
        *,
        control_name: str,
        action: UIControlAction,
        text: str | None,
    ) -> tuple[bool, str | None]:
        self._ensure_windows()
        user32 = ctypes.windll.user32
        needle = control_name.strip().lower()
        found_child: list[int] = []

        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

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

        user32.EnumChildWindows(hwnd, enum_proc(_child_cb), 0)
        if not found_child:
            raise ToolExecutionError(
                f"UI control '{control_name}' was not found inside window {hwnd}."
            )

        target = found_child[0]
        if action == "click":
            user32.SendMessageW(target, _BM_CLICK, 0, 0)
            return True, None
        if action == "focus":
            user32.SetFocus(target)
            return True, None
        if action == "set_text":
            assert text is not None
            user32.SendMessageW(target, _WM_SETTEXT, 0, ctypes.c_wchar_p(text))
            return True, text

        length = int(user32.SendMessageW(target, _WM_GETTEXTLENGTH, 0, 0))
        if length <= 0:
            return True, ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.SendMessageW(target, _WM_GETTEXT, length + 1, buf)
        return True, buf.value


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
    if hwnd is not None:
        all_windows = backend.list_windows(
            app_name=None,
            title_contains=None,
            limit=200,
        )
        matched = next((w for w in all_windows if w.hwnd == hwnd), None)
        if matched is None:
            raise ToolExecutionError(f"Window handle {hwnd} was not found.")
        guard.ensure_allowed(matched.process_name, label="Owning window process")
        if not (_app_variants(app_name) & _app_variants(matched.process_name)):
            raise ToolExecutionError(
                f"Window {hwnd} belongs to '{matched.process_name}', "
                f"not '{app_name}'."
            )
        return matched

    windows = backend.list_windows(
        app_name=app_name,
        title_contains=title_contains,
        limit=10,
    )
    if not windows:
        raise ToolExecutionError(
            f"No open window matched application '{app_name}'."
        )
    chosen = windows[0]
    guard.ensure_allowed(chosen.process_name, label="Owning window process")
    return chosen


class DiscoverInstalledAppsTool(
    BaseTool[DiscoverInstalledAppsInput, DiscoverInstalledAppsOutput]
):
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
    ) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._guard = _AppBoundaryGuard(allowed_applications, protected_processes)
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

        resolved = self._backend.resolve_executable(params.app_name)
        if resolved is None:
            raise ToolExecutionError(
                f"Installed executable for '{params.app_name}' was not found."
            )
        self._guard.ensure_allowed(resolved.app_name)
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
    ) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._guard = _AppBoundaryGuard(allowed_applications, protected_processes)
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
    ) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._guard = _AppBoundaryGuard(allowed_applications, protected_processes)
        self._metadata = ToolMetadata(
            name="manage_window",
            description=(
                "Minimize, maximize, restore, or move/resize an allowlisted window."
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
    ) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._guard = _AppBoundaryGuard(allowed_applications, protected_processes)
        self._metadata = ToolMetadata(
            name="close_application",
            description="Close running instances of an allowlisted application.",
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
        closed_pids = self._backend.close_application(
            params.app_name,
            force=params.force,
            timeout_seconds=params.timeout_seconds,
        )
        return CloseApplicationOutput(
            app_name=_normalize_app_name(params.app_name),
            closed_pids=closed_pids,
            closed_count=len(closed_pids),
            forced=params.force,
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
    ) -> None:
        self._backend = backend or Win32ApplicationBackend()
        self._guard = _AppBoundaryGuard(allowed_applications, protected_processes)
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


def create_windows_app_tools(
    *,
    allowed_applications: Collection[str] = (),
    protected_processes: Collection[str] = _DEFAULT_PROTECTED_PROCESSES,
    backend: WindowsAppBackend | None = None,
) -> tuple[BaseTool, ...]:
    """Instantiate all 7 Windows application, window, and UI control tools."""
    resolved = backend or Win32ApplicationBackend()
    return (
        DiscoverInstalledAppsTool(resolved),
        LaunchApplicationTool(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            backend=resolved,
        ),
        ListWindowsTool(resolved),
        ActivateWindowTool(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            backend=resolved,
        ),
        ManageWindowTool(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            backend=resolved,
        ),
        CloseApplicationTool(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            backend=resolved,
        ),
        InteractUIControlTool(
            allowed_applications=allowed_applications,
            protected_processes=protected_processes,
            backend=resolved,
        ),
    )
