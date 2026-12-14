"""Windows workspace automation tools: window snapping, saved layouts, and clipboard screenshots."""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import time
from collections.abc import Iterable
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

import psutil
from pydantic import Field, model_validator

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.desktop_ops import encode_rgba_to_png
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import resolve_approved_path

SnapPreset = Literal[
    "left_half",
    "right_half",
    "top_half",
    "bottom_half",
    "top_left",
    "top_right",
    "bottom_left",
    "bottom_right",
    "center",
    "maximize",
]
CaptureMode = Literal["full_screen", "active_window", "region"]
WindowVisualState = Literal["normal", "maximized", "minimized"]

_SW_RESTORE = 9
_SW_MAXIMIZE = 3
_SW_MINIMIZE = 6
_MONITOR_DEFAULTTONEAREST = 2
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_IGNORED_WINDOW_CLASSES = frozenset(
    {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow"}
)


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


@dataclass(frozen=True)
class CapturedWindowRect:
    hwnd: int
    process_name: str
    title: str
    x: int
    y: int
    width: int
    height: int
    state: WindowVisualState


@dataclass(frozen=True)
class SavedWindowEntry:
    process_name: str
    title: str
    x: int
    y: int
    width: int
    height: int
    state: WindowVisualState


@dataclass(frozen=True)
class SavedLayoutRecord:
    name: str
    saved_at_utc: str
    windows: tuple[SavedWindowEntry, ...]


@dataclass(frozen=True)
class CaptureResultSnapshot:
    mode: CaptureMode
    width: int
    height: int
    copied_to_clipboard: bool
    output_path: str | None
    bytes_written: int
    window_title: str | None = None


@runtime_checkable
class WorkspaceBackend(Protocol):
    """Injectable OS backend for window snapping, layout snapshots, and clipboard capture."""

    def snap_window(
        self,
        *,
        preset: SnapPreset,
        app_name: str | None,
        title_contains: str | None,
        hwnd: int | None,
        protected_processes: frozenset[str],
    ) -> CapturedWindowRect: ...

    def list_open_windows(
        self,
        *,
        include_minimized: bool,
    ) -> tuple[CapturedWindowRect, ...]: ...

    def apply_window_placement(
        self,
        hwnd: int,
        *,
        x: int,
        y: int,
        width: int,
        height: int,
        state: WindowVisualState,
    ) -> CapturedWindowRect: ...

    def capture_screen(
        self,
        *,
        mode: CaptureMode,
        region: tuple[int, int, int, int] | None,
        copy_to_clipboard: bool,
        output_path: Path | None,
        overwrite: bool,
    ) -> CaptureResultSnapshot: ...


def compute_snap_rect(
    work_area: tuple[int, int, int, int],
    preset: SnapPreset,
) -> tuple[int, int, int, int]:
    """Compute target (x, y, width, height) inside monitor work area (left, top, right, bottom)."""
    left, top, right, bottom = work_area
    w = max(200, right - left)
    h = max(200, bottom - top)
    half_w = w // 2
    half_h = h // 2

    if preset == "left_half":
        return (left, top, half_w, h)
    if preset == "right_half":
        return (left + half_w, top, w - half_w, h)
    if preset == "top_half":
        return (left, top, w, half_h)
    if preset == "bottom_half":
        return (left, top + half_h, w, h - half_h)
    if preset == "top_left":
        return (left, top, half_w, half_h)
    if preset == "top_right":
        return (left + half_w, top, w - half_w, half_h)
    if preset == "bottom_left":
        return (left, top + half_h, half_w, h - half_h)
    if preset == "bottom_right":
        return (left + half_w, top + half_h, w - half_w, h - half_h)
    if preset == "center":
        cw = int(w * 0.75)
        ch = int(h * 0.80)
        return (left + (w - cw) // 2, top + (h - ch) // 2, cw, ch)
    return (left, top, w, h)


class WindowsWorkspaceBackend:
    """Native Win32 implementation using user32, gdi32, dwmapi, and win32clipboard."""

    @staticmethod
    def _set_dpi_aware_context():
        user32 = ctypes.windll.user32
        try:
            user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p
            return user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            return None

    @staticmethod
    def _restore_dpi_context(prev) -> None:
        if prev:
            try:
                ctypes.windll.user32.SetThreadDpiAwarenessContext(prev)
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

    @staticmethod
    def _window_title(hwnd: int) -> str:
        user32 = ctypes.windll.user32
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip()

    @staticmethod
    def _window_class(hwnd: int) -> str:
        buf = ctypes.create_unicode_buffer(256)
        ctypes.windll.user32.GetClassNameW(hwnd, buf, 256)
        return buf.value.strip()

    @staticmethod
    def _window_process_name(hwnd: int) -> str:
        pid = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value <= 4:
            return ""
        try:
            return psutil.Process(pid.value).name()
        except psutil.NoSuchProcess, psutil.AccessDenied:
            return ""

    @staticmethod
    def _window_rect(hwnd: int, *, extended: bool = False) -> tuple[int, int, int, int]:
        rect = wintypes.RECT()
        if extended:
            try:
                hr = ctypes.windll.dwmapi.DwmGetWindowAttribute(
                    wintypes.HWND(hwnd),
                    wintypes.DWORD(_DWMWA_EXTENDED_FRAME_BOUNDS),
                    ctypes.byref(rect),
                    ctypes.sizeof(rect),
                )
                if hr == 0 and rect.right > rect.left and rect.bottom > rect.top:
                    return (rect.left, rect.top, rect.right, rect.bottom)
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)
        if not ctypes.windll.user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            raise ToolExecutionError(f"Unable to read bounds for window handle {hwnd}.")
        return (rect.left, rect.top, rect.right, rect.bottom)

    @classmethod
    def _inspect_hwnd(cls, hwnd: int) -> CapturedWindowRect | None:
        user32 = ctypes.windll.user32
        if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd):
            return None
        title = cls._window_title(hwnd)
        if not title:
            return None
        if cls._window_class(hwnd) in _IGNORED_WINDOW_CLASSES:
            return None
        proc_name = cls._window_process_name(hwnd)
        if not proc_name:
            return None
        left, top, right, bottom = cls._window_rect(hwnd, extended=False)
        width = max(0, right - left)
        height = max(0, bottom - top)
        is_min = bool(user32.IsIconic(hwnd))
        is_max = bool(user32.IsZoomed(hwnd))
        if not is_min and (width < 50 or height < 50):
            return None
        state: WindowVisualState = "minimized" if is_min else ("maximized" if is_max else "normal")
        return CapturedWindowRect(
            hwnd=int(hwnd),
            process_name=proc_name,
            title=title,
            x=left,
            y=top,
            width=width,
            height=height,
            state=state,
        )

    def list_open_windows(
        self,
        *,
        include_minimized: bool,
    ) -> tuple[CapturedWindowRect, ...]:
        user32 = ctypes.windll.user32
        found: list[CapturedWindowRect] = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def _cb(hwnd: int, _lparam: int) -> bool:
            info = self._inspect_hwnd(int(hwnd))
            if info is not None and (include_minimized or info.state != "minimized"):
                found.append(info)
            return True

        user32.EnumWindows(WNDENUMPROC(_cb), 0)
        return tuple(found)

    @staticmethod
    def _monitor_work_area(hwnd: int) -> tuple[int, int, int, int]:
        user32 = ctypes.windll.user32
        hmon = user32.MonitorFromWindow(wintypes.HWND(hwnd), _MONITOR_DEFAULTTONEAREST)
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcWork
            return (r.left, r.top, r.right, r.bottom)
        rect = wintypes.RECT()
        user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
        return (rect.left, rect.top, rect.right, rect.bottom)

    def _resolve_target_hwnd(
        self,
        *,
        app_name: str | None,
        title_contains: str | None,
        hwnd: int | None,
    ) -> CapturedWindowRect:
        if hwnd is not None:
            info = self._inspect_hwnd(hwnd)
            if info is None:
                raise ToolExecutionError(
                    f"Window handle {hwnd} is not visible or no longer exists."
                )
            return info

        if app_name is None and title_contains is None:
            fg = int(ctypes.windll.user32.GetForegroundWindow())
            info = self._inspect_hwnd(fg)
            if info is None:
                raise ToolExecutionError("No active foreground desktop window could be resolved.")
            return info

        windows = self.list_open_windows(include_minimized=True)
        norm_app = app_name.strip().lower().removesuffix(".exe") if app_name else None
        norm_title = title_contains.strip().lower() if title_contains else None

        for win in windows:
            proc_stem = win.process_name.lower().removesuffix(".exe")
            if norm_app and norm_app != proc_stem and norm_app not in win.process_name.lower():
                continue
            if norm_title and norm_title not in win.title.lower():
                continue
            return win

        raise ToolExecutionError(
            f"No open window matched app_name={app_name!r}, title_contains={title_contains!r}."
        )

    def apply_window_placement(
        self,
        hwnd: int,
        *,
        x: int,
        y: int,
        width: int,
        height: int,
        state: WindowVisualState,
    ) -> CapturedWindowRect:
        user32 = ctypes.windll.user32
        if state == "minimized":
            user32.ShowWindow(wintypes.HWND(hwnd), _SW_MINIMIZE)
        elif state == "maximized":
            user32.ShowWindow(wintypes.HWND(hwnd), _SW_MAXIMIZE)
        else:
            user32.ShowWindow(wintypes.HWND(hwnd), _SW_RESTORE)
            ok = user32.MoveWindow(
                wintypes.HWND(hwnd), int(x), int(y), int(width), int(height), True
            )
            if not ok:
                raise ToolExecutionError(f"MoveWindow failed for hwnd={hwnd}.")
        updated = self._inspect_hwnd(hwnd)
        if updated is None:
            raise ToolExecutionError(f"Window hwnd={hwnd} became unavailable after placement.")
        return updated

    def snap_window(
        self,
        *,
        preset: SnapPreset,
        app_name: str | None,
        title_contains: str | None,
        hwnd: int | None,
        protected_processes: frozenset[str],
    ) -> CapturedWindowRect:
        target = self._resolve_target_hwnd(
            app_name=app_name,
            title_contains=title_contains,
            hwnd=hwnd,
        )
        norm_prot = {p.lower() for p in protected_processes}
        stem = target.process_name.lower().removesuffix(".exe")
        if target.process_name.lower() in norm_prot or stem in norm_prot:
            raise ToolExecutionError(
                f"Window '{target.title}' ({target.process_name}) is protected by policy."
            )

        if preset == "maximize":
            return self.apply_window_placement(
                target.hwnd,
                x=target.x,
                y=target.y,
                width=target.width,
                height=target.height,
                state="maximized",
            )

        work_area = self._monitor_work_area(target.hwnd)
        tx, ty, tw, th = compute_snap_rect(work_area, preset)
        return self.apply_window_placement(
            target.hwnd,
            x=tx,
            y=ty,
            width=tw,
            height=th,
            state="normal",
        )

    @staticmethod
    def _write_dib_to_clipboard(dib_bytes: bytes) -> None:
        import win32clipboard

        last_err: Exception | None = None
        for _ in range(5):
            try:
                win32clipboard.OpenClipboard()
                try:
                    win32clipboard.EmptyClipboard()
                    win32clipboard.SetClipboardData(win32clipboard.CF_DIB, dib_bytes)
                    return
                finally:
                    win32clipboard.CloseClipboard()
            except Exception as exc:
                last_err = exc
                time.sleep(0.05)
        raise ToolExecutionError(f"Failed to copy screenshot to clipboard: {last_err}")

    def capture_screen(
        self,
        *,
        mode: CaptureMode,
        region: tuple[int, int, int, int] | None,
        copy_to_clipboard: bool,
        output_path: Path | None,
        overwrite: bool,
    ) -> CaptureResultSnapshot:
        if output_path is not None and output_path.exists() and not overwrite:
            raise ToolExecutionError(
                f"Output file '{output_path}' already exists and overwrite=False."
            )

        prev_dpi = self._set_dpi_aware_context()
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        window_title: str | None = None

        try:
            if mode == "full_screen":
                left = int(user32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
                top = int(user32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
                width = int(user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
                height = int(user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
            elif mode == "active_window":
                fg = int(user32.GetForegroundWindow())
                if not fg:
                    raise ToolExecutionError("No active foreground window found to capture.")
                window_title = self._window_title(fg) or None
                wl, wt, wr, wb = self._window_rect(fg, extended=True)
                left, top, width, height = wl, wt, wr - wl, wb - wt
            else:
                if region is None:
                    raise ToolExecutionError("Region coordinates are required when mode='region'.")
                left, top, width, height = region

            if width <= 0 or height <= 0:
                raise ToolExecutionError(
                    f"Invalid capture dimensions ({width}x{height}) for mode='{mode}'."
                )

            hdc_screen = user32.GetDC(0)
            if not hdc_screen:
                raise ToolExecutionError("Failed to acquire desktop device context.")
            hdc_mem = None
            hbitmap = None
            old_obj = None
            try:
                hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
                hbitmap = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
                if not hdc_mem or not hbitmap:
                    raise ToolExecutionError("Failed to allocate GDI bitmap for screenshot.")
                old_obj = gdi32.SelectObject(hdc_mem, hbitmap)
                srccopy_captureblt = 0x00CC0020 | 0x40000000
                if not gdi32.BitBlt(
                    hdc_mem, 0, 0, width, height, hdc_screen, left, top, srccopy_captureblt
                ):
                    raise ToolExecutionError("BitBlt screen capture failed.")

                # Bottom-up 32-bit BGRA DIB (standard CF_DIB format)
                bmi = _BITMAPINFO()
                bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                bmi.bmiHeader.biWidth = width
                bmi.bmiHeader.biHeight = height
                bmi.bmiHeader.biPlanes = 1
                bmi.bmiHeader.biBitCount = 32
                bmi.bmiHeader.biCompression = 0  # BI_RGB
                buf_size = width * height * 4
                bmi.bmiHeader.biSizeImage = buf_size
                pixel_buf = ctypes.create_string_buffer(buf_size)

                lines = gdi32.GetDIBits(
                    hdc_mem,
                    hbitmap,
                    0,
                    height,
                    pixel_buf,
                    ctypes.byref(bmi),
                    0,  # DIB_RGB_COLORS
                )
                if lines != height:
                    raise ToolExecutionError(f"GetDIBits captured {lines}/{height} scanlines.")
                bottom_up_bgra = pixel_buf.raw
                dib_payload = bytes(bmi.bmiHeader) + bottom_up_bgra
            finally:
                if old_obj and hdc_mem:
                    gdi32.SelectObject(hdc_mem, old_obj)
                if hbitmap:
                    gdi32.DeleteObject(hbitmap)
                if hdc_mem:
                    gdi32.DeleteDC(hdc_mem)
                user32.ReleaseDC(0, hdc_screen)

            if copy_to_clipboard:
                self._write_dib_to_clipboard(dib_payload)

            bytes_written = 0
            saved_path_str: str | None = None
            if output_path is not None:
                row_bytes = width * 4
                top_down_bgra = b"".join(
                    bottom_up_bgra[(height - 1 - y) * row_bytes : (height - y) * row_bytes]
                    for y in range(height)
                )
                png_bytes = encode_rgba_to_png(width, height, top_down_bgra)
                output_path.parent.mkdir(parents=True, exist_ok=True)
                output_path.write_bytes(png_bytes)
                bytes_written = len(png_bytes)
                saved_path_str = str(output_path)

            return CaptureResultSnapshot(
                mode=mode,
                width=width,
                height=height,
                copied_to_clipboard=copy_to_clipboard,
                output_path=saved_path_str,
                bytes_written=bytes_written,
                window_title=window_title,
            )
        finally:
            self._restore_dpi_context(prev_dpi)


class LayoutStore:
    """Atomic JSON persistence for named desktop window layouts."""

    def __init__(self, file_path: Path) -> None:
        self._file_path = file_path

    def load_all(self) -> dict[str, SavedLayoutRecord]:
        if not self._file_path.exists():
            return {}
        try:
            raw = json.loads(self._file_path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return {}
        if not isinstance(raw, dict):
            return {}
        out: dict[str, SavedLayoutRecord] = {}
        for name, item in raw.items():
            if not isinstance(item, dict):
                continue
            entries: list[SavedWindowEntry] = []
            for w in item.get("windows", []):
                if not isinstance(w, dict):
                    continue
                state = w.get("state", "normal")
                if state not in ("normal", "maximized", "minimized"):
                    state = "normal"
                entries.append(
                    SavedWindowEntry(
                        process_name=str(w.get("process_name", "")),
                        title=str(w.get("title", "")),
                        x=int(w.get("x", 0)),
                        y=int(w.get("y", 0)),
                        width=max(100, int(w.get("width", 800))),
                        height=max(100, int(w.get("height", 600))),
                        state=state,
                    )
                )
            out[str(name)] = SavedLayoutRecord(
                name=str(name),
                saved_at_utc=str(item.get("saved_at_utc", "")),
                windows=tuple(entries),
            )
        return out

    def save_layout(self, record: SavedLayoutRecord) -> None:
        existing = self.load_all()
        existing[record.name] = record
        serialized = {
            name: {
                "saved_at_utc": rec.saved_at_utc,
                "windows": [
                    {
                        "process_name": w.process_name,
                        "title": w.title,
                        "x": w.x,
                        "y": w.y,
                        "width": w.width,
                        "height": w.height,
                        "state": w.state,
                    }
                    for w in rec.windows
                ],
            }
            for name, rec in sorted(existing.items())
        }
        self._file_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(serialized, indent=2), encoding="utf-8")
        os.replace(tmp, self._file_path)


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class SnapWindowInput(StrictToolModel):
    """Snap or tile a desktop window (or the currently active window) to a screen preset."""

    preset: SnapPreset
    app_name: str | None = Field(default=None, min_length=1, max_length=260)
    title_contains: str | None = Field(default=None, min_length=1, max_length=200)
    hwnd: int | None = Field(default=None, ge=1)


class WindowPlacementInfo(StrictToolModel):
    hwnd: int = Field(ge=1)
    process_name: str
    title: str
    x: int
    y: int
    width: int = Field(ge=0)
    height: int = Field(ge=0)
    state: WindowVisualState


class SnapWindowOutput(StrictToolModel):
    preset: SnapPreset
    window: WindowPlacementInfo
    applied: bool = True


class ListWindowLayoutsInput(StrictToolModel):
    """List all saved desktop window layouts."""


class SavedLayoutSummary(StrictToolModel):
    name: str
    saved_at_utc: str
    window_count: int = Field(ge=0)
    apps: tuple[str, ...] = ()


class ListWindowLayoutsOutput(StrictToolModel):
    layouts: tuple[SavedLayoutSummary, ...]
    count: int = Field(ge=0)


class SaveWindowLayoutInput(StrictToolModel):
    """Save current desktop window positions and sizes under a named layout."""

    layout_name: str = Field(min_length=1, max_length=80)
    include_minimized: bool = False


class SaveWindowLayoutOutput(StrictToolModel):
    layout_name: str
    saved_at_utc: str
    window_count: int = Field(ge=0)
    apps: tuple[str, ...] = ()


class RestoreWindowLayoutInput(StrictToolModel):
    """Restore open windows to their saved positions from a named layout."""

    layout_name: str = Field(min_length=1, max_length=80)


class RestoreWindowLayoutOutput(StrictToolModel):
    layout_name: str
    restored_count: int = Field(ge=0)
    missing_count: int = Field(ge=0)
    restored_apps: tuple[str, ...] = ()
    missing_apps: tuple[str, ...] = ()


class CaptureScreenToClipboardInput(StrictToolModel):
    """Capture full-screen, active-window, or custom-region screenshot to clipboard and/or file."""

    mode: CaptureMode = "full_screen"
    copy_to_clipboard: bool = True
    output_path: str | None = Field(default=None, min_length=1, max_length=600)
    overwrite: bool = False
    region_left: int | None = Field(default=None, ge=-32768, le=32768)
    region_top: int | None = Field(default=None, ge=-32768, le=32768)
    region_width: int | None = Field(default=None, ge=1, le=16384)
    region_height: int | None = Field(default=None, ge=1, le=8640)

    @model_validator(mode="after")
    def validate_capture_args(self) -> CaptureScreenToClipboardInput:
        if not self.copy_to_clipboard and self.output_path is None:
            raise ValueError("Specify copy_to_clipboard=True, output_path, or both.")
        if self.mode == "region":
            if None in (self.region_left, self.region_top, self.region_width, self.region_height):
                raise ValueError(
                    "mode='region' requires region_left, region_top, "
                    "region_width, and region_height."
                )
        return self


class CaptureScreenToClipboardOutput(StrictToolModel):
    mode: CaptureMode
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    copied_to_clipboard: bool
    output_path: str | None = None
    bytes_written: int = Field(ge=0)
    window_title: str | None = None


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class SnapWindowTool(BaseTool[SnapWindowInput, SnapWindowOutput]):
    def __init__(
        self,
        backend: WorkspaceBackend,
        protected_processes: Iterable[str],
    ) -> None:
        self._backend = backend
        self._protected = frozenset(p.lower() for p in protected_processes)
        self._metadata = ToolMetadata(
            name="snap_window",
            description=(
                "Snap or tile a desktop window (or the active window) to left_half, right_half, "
                "top_half, bottom_half, quadrants, center, or maximize."
            ),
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
    def input_model(self) -> type[SnapWindowInput]:
        return SnapWindowInput

    @property
    def output_model(self) -> type[SnapWindowOutput]:
        return SnapWindowOutput

    async def execute(self, params: SnapWindowInput) -> SnapWindowOutput:
        win = await asyncio.to_thread(
            self._backend.snap_window,
            preset=params.preset,
            app_name=params.app_name,
            title_contains=params.title_contains,
            hwnd=params.hwnd,
            protected_processes=self._protected,
        )
        return SnapWindowOutput(
            preset=params.preset,
            window=WindowPlacementInfo(
                hwnd=win.hwnd,
                process_name=win.process_name,
                title=win.title,
                x=win.x,
                y=win.y,
                width=win.width,
                height=win.height,
                state=win.state,
            ),
            applied=True,
        )


class ListWindowLayoutsTool(BaseTool[ListWindowLayoutsInput, ListWindowLayoutsOutput]):
    def __init__(self, store: LayoutStore) -> None:
        self._store = store
        self._metadata = ToolMetadata(
            name="list_window_layouts",
            description="List saved desktop window layouts with their window counts and app names.",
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
    def input_model(self) -> type[ListWindowLayoutsInput]:
        return ListWindowLayoutsInput

    @property
    def output_model(self) -> type[ListWindowLayoutsOutput]:
        return ListWindowLayoutsOutput

    async def execute(self, params: ListWindowLayoutsInput) -> ListWindowLayoutsOutput:
        _ = params
        records = await asyncio.to_thread(self._store.load_all)
        summaries = tuple(
            SavedLayoutSummary(
                name=rec.name,
                saved_at_utc=rec.saved_at_utc,
                window_count=len(rec.windows),
                apps=tuple(sorted({w.process_name for w in rec.windows})),
            )
            for rec in records.values()
        )
        return ListWindowLayoutsOutput(layouts=summaries, count=len(summaries))


class SaveWindowLayoutTool(BaseTool[SaveWindowLayoutInput, SaveWindowLayoutOutput]):
    def __init__(self, backend: WorkspaceBackend, store: LayoutStore) -> None:
        self._backend = backend
        self._store = store
        self._metadata = ToolMetadata(
            name="save_window_layout",
            description=(
                "Snapshot current desktop window positions and sizes into a named layout "
                "for later restoration."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SaveWindowLayoutInput]:
        return SaveWindowLayoutInput

    @property
    def output_model(self) -> type[SaveWindowLayoutOutput]:
        return SaveWindowLayoutOutput

    async def execute(self, params: SaveWindowLayoutInput) -> SaveWindowLayoutOutput:
        open_wins = await asyncio.to_thread(
            self._backend.list_open_windows,
            include_minimized=params.include_minimized,
        )
        now = datetime.now(UTC).isoformat()
        entries = tuple(
            SavedWindowEntry(
                process_name=w.process_name,
                title=w.title,
                x=w.x,
                y=w.y,
                width=w.width,
                height=w.height,
                state=w.state,
            )
            for w in open_wins
        )
        rec = SavedLayoutRecord(
            name=params.layout_name.strip(),
            saved_at_utc=now,
            windows=entries,
        )
        await asyncio.to_thread(self._store.save_layout, rec)
        return SaveWindowLayoutOutput(
            layout_name=rec.name,
            saved_at_utc=now,
            window_count=len(entries),
            apps=tuple(sorted({w.process_name for w in entries})),
        )


class RestoreWindowLayoutTool(BaseTool[RestoreWindowLayoutInput, RestoreWindowLayoutOutput]):
    def __init__(
        self,
        backend: WorkspaceBackend,
        store: LayoutStore,
        protected_processes: Iterable[str],
    ) -> None:
        self._backend = backend
        self._store = store
        self._protected = frozenset(p.lower() for p in protected_processes)
        self._metadata = ToolMetadata(
            name="restore_window_layout",
            description=(
                "Restore open desktop windows to their saved positions and sizes "
                "from a named layout."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[RestoreWindowLayoutInput]:
        return RestoreWindowLayoutInput

    @property
    def output_model(self) -> type[RestoreWindowLayoutOutput]:
        return RestoreWindowLayoutOutput

    def _run_sync(self, params: RestoreWindowLayoutInput) -> RestoreWindowLayoutOutput:
        records = self._store.load_all()
        rec = records.get(params.layout_name.strip())
        if rec is None:
            available = ", ".join(sorted(records.keys())) or "none"
            raise ToolExecutionError(
                f"Window layout '{params.layout_name}' not found. Saved layouts: {available}"
            )

        open_wins = list(self._backend.list_open_windows(include_minimized=True))
        used_hwnds: set[int] = set()
        restored: list[str] = []
        missing: list[str] = []

        for saved in rec.windows:
            stem = saved.process_name.lower().removesuffix(".exe")
            if saved.process_name.lower() in self._protected or stem in self._protected:
                continue
            candidates = [
                w
                for w in open_wins
                if w.hwnd not in used_hwnds and w.process_name.lower() == saved.process_name.lower()
            ]
            match = next((w for w in candidates if w.title == saved.title), None)
            if match is None and candidates:
                match = candidates[0]
            if match is None:
                missing.append(saved.process_name)
                continue

            self._backend.apply_window_placement(
                match.hwnd,
                x=saved.x,
                y=saved.y,
                width=saved.width,
                height=saved.height,
                state=saved.state,
            )
            used_hwnds.add(match.hwnd)
            restored.append(match.process_name)

        return RestoreWindowLayoutOutput(
            layout_name=rec.name,
            restored_count=len(restored),
            missing_count=len(missing),
            restored_apps=tuple(restored),
            missing_apps=tuple(missing),
        )

    async def execute(self, params: RestoreWindowLayoutInput) -> RestoreWindowLayoutOutput:
        return await asyncio.to_thread(self._run_sync, params)


class CaptureScreenToClipboardTool(
    BaseTool[CaptureScreenToClipboardInput, CaptureScreenToClipboardOutput]
):
    def __init__(
        self,
        backend: WorkspaceBackend,
        approved_directories: Iterable[Path],
    ) -> None:
        self._backend = backend
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="capture_screen_to_clipboard",
            description=(
                "Capture a full-screen, active-window, or custom-region screenshot and copy it "
                "directly to the Windows clipboard (and optionally save PNG to disk)."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CaptureScreenToClipboardInput]:
        return CaptureScreenToClipboardInput

    @property
    def output_model(self) -> type[CaptureScreenToClipboardOutput]:
        return CaptureScreenToClipboardOutput

    def _run_sync(
        self,
        params: CaptureScreenToClipboardInput,
    ) -> CaptureScreenToClipboardOutput:
        resolved_out: Path | None = None
        if params.output_path is not None:
            resolved_out = resolve_approved_path(
                params.output_path,
                self._approved_dirs,
                must_exist=False,
            )

        region: tuple[int, int, int, int] | None = None
        if params.mode == "region":
            if not (params.region_left is not None):
                raise ToolExecutionError("Invariant failed: params.region_left is not None")
            if not (params.region_top is not None):
                raise ToolExecutionError("Invariant failed: params.region_top is not None")
            if not (params.region_width is not None):
                raise ToolExecutionError("Invariant failed: params.region_width is not None")
            if not (params.region_height is not None):
                raise ToolExecutionError("Invariant failed: params.region_height is not None")
            region = (
                params.region_left,
                params.region_top,
                params.region_width,
                params.region_height,
            )

        snap = self._backend.capture_screen(
            mode=params.mode,
            region=region,
            copy_to_clipboard=params.copy_to_clipboard,
            output_path=resolved_out,
            overwrite=params.overwrite,
        )
        return CaptureScreenToClipboardOutput(
            mode=snap.mode,
            width=snap.width,
            height=snap.height,
            copied_to_clipboard=snap.copied_to_clipboard,
            output_path=snap.output_path,
            bytes_written=snap.bytes_written,
            window_title=snap.window_title,
        )

    async def execute(
        self,
        params: CaptureScreenToClipboardInput,
    ) -> CaptureScreenToClipboardOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_workspace_ops_tools(
    *,
    approved_directories: Iterable[Path],
    layouts_file: Path,
    protected_processes: Iterable[str] = (),
    backend: WorkspaceBackend | None = None,
) -> tuple[Tool, ...]:
    """Create window snapping, layout save/restore, and clipboard screenshot tools."""
    active_backend = backend or WindowsWorkspaceBackend()
    store = LayoutStore(layouts_file)
    return (
        SnapWindowTool(active_backend, protected_processes),
        ListWindowLayoutsTool(store),
        SaveWindowLayoutTool(active_backend, store),
        RestoreWindowLayoutTool(active_backend, store, protected_processes),
        CaptureScreenToClipboardTool(active_backend, approved_directories),
    )
