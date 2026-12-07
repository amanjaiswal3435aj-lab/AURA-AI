"""Controlled Windows desktop operations: clipboard, shortcuts, mouse, screen, alerts."""

import asyncio
import contextlib
import ctypes
import struct
import sys
import time
import zlib
from collections.abc import Callable, Iterator, Sequence
from ctypes import wintypes
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import Field

from aura.tools.base import BaseTool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.file_management import (
    _atomic_write_bytes,
    _normalize_roots,
    _resolve_approved_path,
)

NotificationSink = Callable[[str, str, str], None]

MouseAction = Literal["move", "click", "double_click", "right_click", "scroll"]
NotificationLevel = Literal["info", "warning", "error"]

_MAX_CLIPBOARD_CHARS = 32768
_CF_UNICODETEXT = 13
_GMEM_MOVEABLE = 0x0002
_SRCCOPY = 0x00CC0020
_BI_RGB = 0
_DIB_RGB_COLORS = 0

_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_WHEEL = 0x0800

_MODIFIER_ORDER: dict[str, int] = {"ctrl": 0, "alt": 1, "shift": 2, "win": 3}

_KEY_ALIASES: dict[str, str] = {
    "control": "ctrl",
    "return": "enter",
    "esc": "escape",
    "del": "delete",
    "pgup": "page_up",
    "pgdn": "page_down",
    "windows": "win",
    "meta": "win",
}

_VK_CODES: dict[str, int] = {
    "ctrl": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "enter": 0x0D,
    "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "page_up": 0x21,
    "page_down": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "plus": 0xBB,
    "minus": 0xBD,
    "0": 0x30,
    "a": 0x41,
    "c": 0x43,
    "f": 0x46,
    "l": 0x4C,
    "n": 0x4E,
    "p": 0x50,
    "r": 0x52,
    "s": 0x53,
    "t": 0x54,
    "v": 0x56,
    "w": 0x57,
    "x": 0x58,
    "y": 0x59,
    "z": 0x5A,
    "f4": 0x73,
    "f5": 0x74,
}

ALLOWED_KEYBOARD_SHORTCUTS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("ctrl", "c"),
        ("ctrl", "v"),
        ("ctrl", "x"),
        ("ctrl", "a"),
        ("ctrl", "z"),
        ("ctrl", "y"),
        ("ctrl", "s"),
        ("ctrl", "f"),
        ("ctrl", "n"),
        ("ctrl", "t"),
        ("ctrl", "w"),
        ("ctrl", "p"),
        ("ctrl", "r"),
        ("ctrl", "tab"),
        ("ctrl", "shift", "tab"),
        ("ctrl", "shift", "z"),
        ("ctrl", "plus"),
        ("ctrl", "minus"),
        ("ctrl", "0"),
        ("alt", "tab"),
        ("alt", "left"),
        ("alt", "right"),
        ("enter",),
        ("escape",),
        ("tab",),
        ("space",),
        ("f5",),
        ("up",),
        ("down",),
        ("left",),
        ("right",),
        ("home",),
        ("end",),
        ("page_up",),
        ("page_down",),
    }
)

BLOCKED_KEYBOARD_SHORTCUTS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("ctrl", "alt", "delete"),
        ("alt", "f4"),
        ("win", "l"),
        ("win", "r"),
        ("win", "x"),
        ("ctrl", "shift", "escape"),
    }
)


def normalize_shortcut_keys(keys: Sequence[str]) -> tuple[str, ...]:
    """Normalize key names into canonical (modifiers..., key) order."""
    if not keys or len(keys) > 4:
        raise ToolExecutionError("Keyboard shortcut must contain between 1 and 4 keys.")

    normalized: list[str] = []
    seen: set[str] = set()
    for raw in keys:
        token = _KEY_ALIASES.get(raw.strip().lower(), raw.strip().lower())
        if not token or token not in _VK_CODES:
            raise ToolExecutionError(f"Unsupported key '{raw}' in keyboard shortcut.")
        if token in seen:
            raise ToolExecutionError(f"Duplicate key '{token}' in keyboard shortcut.")
        seen.add(token)
        normalized.append(token)

    modifiers = sorted(
        (k for k in normalized if k in _MODIFIER_ORDER),
        key=lambda k: _MODIFIER_ORDER[k],
    )
    non_modifiers = [k for k in normalized if k not in _MODIFIER_ORDER]
    if len(non_modifiers) != 1:
        raise ToolExecutionError("Keyboard shortcut must contain exactly one non-modifier key.")
    return tuple(modifiers + non_modifiers)


def encode_rgba_to_png(width: int, height: int, bgra_bytes: bytes) -> bytes:
    """Encode raw top-down BGRA pixel bytes into a valid PNG byte stream."""
    expected = width * height * 4
    if len(bgra_bytes) != expected:
        raise ToolExecutionError("Captured bitmap buffer length does not match dimensions.")

    rows = bytearray()
    stride = width * 4
    for y in range(height):
        rows.append(0)  # PNG filter type 0 (None)
        offset = y * stride
        row = bgra_bytes[offset : offset + stride]
        for i in range(0, stride, 4):
            b, g, r = row[i], row[i + 1], row[i + 2]
            rows.extend((r, g, b, 255))

    def _chunk(chunk_type: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    compressed = zlib.compress(bytes(rows), level=6)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", compressed)
        + _chunk(b"IEND", b"")
    )


class ReadClipboardInput(StrictToolModel):
    """Input model for reading plain UTF-8 text from the clipboard."""

    max_chars: int = Field(default=8000, ge=1, le=_MAX_CLIPBOARD_CHARS)


class ReadClipboardOutput(StrictToolModel):
    """Plain text currently stored on the desktop clipboard."""

    text: str
    char_count: int = Field(ge=0)
    truncated: bool


class WriteClipboardInput(StrictToolModel):
    """Input model for placing UTF-8 text onto the desktop clipboard."""

    text: str = Field(max_length=_MAX_CLIPBOARD_CHARS)


class WriteClipboardOutput(StrictToolModel):
    """Summary of text written to the desktop clipboard."""

    char_count: int = Field(ge=0)
    written: bool


class SendKeyboardShortcutInput(StrictToolModel):
    """Input model for dispatching an allowlisted keyboard shortcut."""

    keys: tuple[str, ...] = Field(min_length=1, max_length=4)


class SendKeyboardShortcutOutput(StrictToolModel):
    """Outcome of sending a normalized keyboard shortcut."""

    shortcut: str
    keys: tuple[str, ...]
    sent: bool


class PerformMouseActionInput(StrictToolModel):
    """Input model for an authorized mouse action within virtual screen bounds."""

    action: MouseAction
    x: int = Field(ge=-32768, le=32768)
    y: int = Field(ge=-32768, le=32768)
    scroll_delta: int = Field(default=0, ge=-2400, le=2400)


class PerformMouseActionOutput(StrictToolModel):
    """Outcome of a bounded mouse action."""

    action: MouseAction
    x: int
    y: int
    scroll_delta: int
    performed: bool


class CaptureScreenshotInput(StrictToolModel):
    """Input model for capturing a PNG screenshot into an approved directory."""

    output_path: str = Field(min_length=1, max_length=600)
    overwrite: bool = False
    region_left: int | None = Field(default=None, ge=-32768, le=32768)
    region_top: int | None = Field(default=None, ge=-32768, le=32768)
    region_width: int | None = Field(default=None, ge=1, le=16384)
    region_height: int | None = Field(default=None, ge=1, le=8640)


class CaptureScreenshotOutput(StrictToolModel):
    """Metadata for a saved desktop screenshot."""

    output_path: str
    width: int = Field(ge=1)
    height: int = Field(ge=1)
    bytes_written: int = Field(ge=1)


class SendDesktopNotificationInput(StrictToolModel):
    """Input model for displaying a local desktop notification."""

    title: str = Field(min_length=1, max_length=120)
    message: str = Field(min_length=1, max_length=500)
    level: NotificationLevel = "info"


class SendDesktopNotificationOutput(StrictToolModel):
    """Outcome of dispatching a local desktop notification."""

    title: str
    message: str
    level: NotificationLevel
    delivered: bool
    note: str | None = None


@runtime_checkable
class DesktopBackend(Protocol):
    """Injectable OS backend for clipboard, input, screenshot, and notification ops."""

    def read_clipboard(self) -> str: ...

    def write_clipboard(self, text: str) -> None: ...

    def send_keyboard_shortcut(self, keys: tuple[str, ...]) -> None: ...

    def get_screen_size(self) -> tuple[int, int]: ...

    def perform_mouse_action(
        self,
        *,
        action: MouseAction,
        x: int,
        y: int,
        scroll_delta: int,
    ) -> None: ...

    def capture_screenshot(
        self,
        *,
        region: tuple[int, int, int, int] | None,
    ) -> tuple[bytes, int, int]: ...

    def send_notification(
        self,
        *,
        title: str,
        message: str,
        level: NotificationLevel,
    ) -> bool: ...


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", ctypes.c_int32),
        ("dy", ctypes.c_int32),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", _MOUSEINPUT),
        ("ki", _KEYBDINPUT),
        ("hi", _HARDWAREINPUT),
    ]


class _INPUT(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("union", _INPUT_UNION),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", ctypes.c_uint32 * 3),
    ]


_SM_CXSCREEN = 0
_SM_CYSCREEN = 1
_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79
_CAPTUREBLT = 0x40000000
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_HGDI_ERROR = ctypes.c_void_p(-1).value
_GR_GDIOBJECTS = 0
_CLIPBOARD_OPEN_RETRIES = 5
_CLIPBOARD_RETRY_DELAY_SECONDS = 0.015

_WIN32_APIS_CACHE: tuple[ctypes.WinDLL, ctypes.WinDLL, ctypes.WinDLL] | None = None


def _get_win32_desktop_apis() -> tuple[ctypes.WinDLL, ctypes.WinDLL, ctypes.WinDLL]:
    """Load private user32, kernel32, and gdi32 handles with 64-bit-safe signatures."""
    global _WIN32_APIS_CACHE
    if sys.platform != "win32":
        raise ToolExecutionError("Win32DesktopBackend requires Microsoft Windows.")
    if _WIN32_APIS_CACHE is not None:
        return _WIN32_APIS_CACHE

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    # user32 clipboard, input, display, DC, and resource signatures
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_INPUT), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    user32.SetCursorPos.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.MessageBeep.argtypes = [wintypes.UINT]
    user32.MessageBeep.restype = wintypes.BOOL
    user32.GetGuiResources.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    user32.GetGuiResources.restype = wintypes.DWORD

    if hasattr(user32, "SetThreadDpiAwarenessContext"):
        user32.SetThreadDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetThreadDpiAwarenessContext.restype = ctypes.c_void_p

    # kernel32 global memory and process handle signatures
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL
    kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE

    # gdi32 DC and DIB-section signatures
    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.BitBlt.argtypes = [
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HDC,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
    ]
    gdi32.BitBlt.restype = wintypes.BOOL
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = ctypes.c_int
    gdi32.GdiFlush.argtypes = []
    gdi32.GdiFlush.restype = wintypes.BOOL
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL

    _WIN32_APIS_CACHE = (user32, kernel32, gdi32)
    return _WIN32_APIS_CACHE


def _get_current_process_gdi_count() -> int:
    """Return the active process GDI handle count on Windows for leak verification."""
    user32, kernel32, _ = _get_win32_desktop_apis()
    proc = kernel32.GetCurrentProcess()
    return int(user32.GetGuiResources(proc, _GR_GDIOBJECTS))


@contextlib.contextmanager
def _per_monitor_dpi_context(user32: Any) -> Iterator[None]:
    """Temporarily enter per-monitor-v2 DPI awareness on the calling worker thread."""
    setter = getattr(user32, "SetThreadDpiAwarenessContext", None)
    if setter is None:
        yield
        return
    prev = setter(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)
    try:
        yield
    finally:
        if prev:
            setter(prev)


def _backend_screen_bounds(backend: DesktopBackend) -> tuple[int, int, int, int]:
    """Return (left, top, width, height) virtual screen bounds from a DesktopBackend."""
    bounds_fn = getattr(backend, "get_virtual_screen_bounds", None)
    if callable(bounds_fn):
        return bounds_fn()
    width, height = backend.get_screen_size()
    return 0, 0, width, height


class Win32DesktopBackend:
    """Native Windows desktop backend using typed ctypes user32/kernel32/gdi32."""

    def __init__(
        self,
        notification_sink: NotificationSink | None = None,
        *,
        apis_provider: Callable[[], tuple[Any, Any, Any]] | None = None,
    ) -> None:
        self._notification_sink = notification_sink
        self._apis_provider = apis_provider

    def _apis(self) -> tuple[Any, Any, Any]:
        if self._apis_provider is not None:
            return self._apis_provider()
        return _get_win32_desktop_apis()

    @staticmethod
    def _open_clipboard_with_retry(user32: Any) -> None:
        for attempt in range(_CLIPBOARD_OPEN_RETRIES):
            if user32.OpenClipboard(None):
                return
            if attempt + 1 < _CLIPBOARD_OPEN_RETRIES:
                time.sleep(_CLIPBOARD_RETRY_DELAY_SECONDS)
        raise ToolExecutionError("Could not open Windows clipboard.")

    def read_clipboard(self) -> str:
        user32, kernel32, _ = self._apis()
        self._open_clipboard_with_retry(user32)
        try:
            if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
                return ""
            handle = user32.GetClipboardData(_CF_UNICODETEXT)
            if not handle:
                return ""
            size_bytes = int(kernel32.GlobalSize(handle))
            if size_bytes <= 0:
                return ""
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                max_utf16_units = min(size_bytes // 2, _MAX_CLIPBOARD_CHARS + 1)
                if max_utf16_units <= 0:
                    return ""
                raw_text = ctypes.wstring_at(ptr, max_utf16_units)
                nul_idx = raw_text.find("\x00")
                return raw_text[:nul_idx] if nul_idx >= 0 else raw_text
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()

    def write_clipboard(self, text: str) -> None:
        user32, kernel32, _ = self._apis()
        encoded = text.encode("utf-16-le") + b"\x00\x00"

        self._open_clipboard_with_retry(user32)
        try:
            if not user32.EmptyClipboard():
                raise ToolExecutionError("Failed to clear Windows clipboard.")
            hglobal = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
            if not hglobal:
                raise ToolExecutionError("Failed to allocate clipboard memory.")
            ownership_transferred = False
            try:
                ptr = kernel32.GlobalLock(hglobal)
                if not ptr:
                    raise ToolExecutionError("Failed to lock clipboard memory.")
                try:
                    ctypes.memmove(ptr, encoded, len(encoded))
                finally:
                    kernel32.GlobalUnlock(hglobal)
                if not user32.SetClipboardData(_CF_UNICODETEXT, hglobal):
                    raise ToolExecutionError("Failed to set clipboard text data.")
                ownership_transferred = True
            finally:
                # Windows owns hglobal once SetClipboardData succeeds; never double-free.
                if not ownership_transferred:
                    kernel32.GlobalFree(hglobal)
        finally:
            user32.CloseClipboard()

    def send_keyboard_shortcut(self, keys: tuple[str, ...]) -> None:
        user32, _, _ = self._apis()
        inputs: list[_INPUT] = []
        for key in keys:
            vk = _VK_CODES[key]
            inputs.append(_INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk))))
        for key in reversed(keys):
            vk = _VK_CODES[key]
            inputs.append(
                _INPUT(
                    type=_INPUT_KEYBOARD,
                    union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=_KEYEVENTF_KEYUP)),
                )
            )
        array = (_INPUT * len(inputs))(*inputs)
        sent = int(user32.SendInput(len(inputs), array, ctypes.sizeof(_INPUT)))
        if sent != len(inputs):
            raise ToolExecutionError("Windows rejected part of the keyboard input sequence.")

    def get_virtual_screen_bounds(self) -> tuple[int, int, int, int]:
        """Return (left, top, width, height) of the DPI-aware virtual desktop."""
        user32, _, _ = self._apis()
        with _per_monitor_dpi_context(user32):
            v_width = int(user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN))
            v_height = int(user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN))
            if v_width > 0 and v_height > 0:
                v_left = int(user32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
                v_top = int(user32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
                return v_left, v_top, v_width, v_height
            width = max(1, int(user32.GetSystemMetrics(_SM_CXSCREEN)))
            height = max(1, int(user32.GetSystemMetrics(_SM_CYSCREEN)))
            return 0, 0, width, height

    def get_screen_size(self) -> tuple[int, int]:
        _, _, width, height = self.get_virtual_screen_bounds()
        return width, height

    def perform_mouse_action(
        self,
        *,
        action: MouseAction,
        x: int,
        y: int,
        scroll_delta: int,
    ) -> None:
        user32, _, _ = self._apis()
        with _per_monitor_dpi_context(user32):
            if not user32.SetCursorPos(int(x), int(y)):
                raise ToolExecutionError(f"Failed to move mouse cursor to ({x}, {y}).")
            if action == "move":
                return

            events: list[_INPUT] = []
            if action == "click":
                flags = (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP)
            elif action == "double_click":
                flags = (
                    _MOUSEEVENTF_LEFTDOWN,
                    _MOUSEEVENTF_LEFTUP,
                    _MOUSEEVENTF_LEFTDOWN,
                    _MOUSEEVENTF_LEFTUP,
                )
            elif action == "right_click":
                flags = (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP)
            else:
                events.append(
                    _INPUT(
                        type=_INPUT_MOUSE,
                        union=_INPUT_UNION(
                            mi=_MOUSEINPUT(
                                mouseData=ctypes.c_uint32(scroll_delta & 0xFFFFFFFF).value,
                                dwFlags=_MOUSEEVENTF_WHEEL,
                            )
                        ),
                    )
                )
                flags = ()

            for flag in flags:
                events.append(
                    _INPUT(type=_INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=flag)))
                )

            if events:
                arr = (_INPUT * len(events))(*events)
                sent = int(user32.SendInput(len(events), arr, ctypes.sizeof(_INPUT)))
                if sent != len(events):
                    raise ToolExecutionError("Windows rejected part of the mouse input sequence.")

    def capture_screenshot(
        self,
        *,
        region: tuple[int, int, int, int] | None,
    ) -> tuple[bytes, int, int]:
        user32, _, gdi32 = self._apis()
        with _per_monitor_dpi_context(user32):
            v_left, v_top, v_width, v_height = self.get_virtual_screen_bounds()
            if region is None:
                left, top, width, height = v_left, v_top, v_width, v_height
            else:
                left, top, width, height = region
                if (
                    width <= 0
                    or height <= 0
                    or left < v_left
                    or top < v_top
                    or left + width > v_left + v_width
                    or top + height > v_top + v_height
                ):
                    raise ToolExecutionError(
                        f"Screenshot region ({left}, {top}, {width}x{height}) exceeds "
                        f"virtual display bounds ({v_left}, {v_top}, {v_width}x{v_height})."
                    )

            hdc_screen = user32.GetDC(None)
            if not hdc_screen:
                raise ToolExecutionError("Could not acquire screen device context.")
            hdc_mem = None
            hbmp = None
            try:
                hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
                if not hdc_mem:
                    raise ToolExecutionError("Could not create compatible memory DC.")

                bmi = _BITMAPINFO()
                bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                bmi.bmiHeader.biWidth = width
                bmi.bmiHeader.biHeight = -height  # top-down 32-bit BGRA DIB section
                bmi.bmiHeader.biPlanes = 1
                bmi.bmiHeader.biBitCount = 32
                bmi.bmiHeader.biCompression = _BI_RGB

                bits_ptr = ctypes.c_void_p()
                hbmp = gdi32.CreateDIBSection(
                    hdc_mem,
                    ctypes.byref(bmi),
                    _DIB_RGB_COLORS,
                    ctypes.byref(bits_ptr),
                    None,
                    0,
                )
                if not hbmp or not bits_ptr.value:
                    raise ToolExecutionError("Failed to allocate DIB section for screenshot.")

                old_obj = gdi32.SelectObject(hdc_mem, hbmp)
                if not old_obj or old_obj == _HGDI_ERROR:
                    raise ToolExecutionError("Failed to select DIB section into memory DC.")
                try:
                    ok = gdi32.BitBlt(
                        hdc_mem,
                        0,
                        0,
                        width,
                        height,
                        hdc_screen,
                        left,
                        top,
                        _SRCCOPY | _CAPTUREBLT,
                    )
                    if not ok:
                        raise ToolExecutionError("Screen BitBlt capture failed.")
                    gdi32.GdiFlush()
                finally:
                    # Always deselect hbmp before reading/deleting GDI objects.
                    gdi32.SelectObject(hdc_mem, old_obj)

                pixel_bytes = ctypes.string_at(bits_ptr.value, width * height * 4)
                return encode_rgba_to_png(width, height, pixel_bytes), width, height
            finally:
                if hbmp:
                    gdi32.DeleteObject(hbmp)
                if hdc_mem:
                    gdi32.DeleteDC(hdc_mem)
                user32.ReleaseDC(None, hdc_screen)

    def send_notification(
        self,
        *,
        title: str,
        message: str,
        level: NotificationLevel,
    ) -> bool:
        if self._notification_sink is not None:
            self._notification_sink(title, message, level)
            return True
        # No GUI/toast notification sink is attached; do not claim visual delivery.
        return False


class ReadClipboardTool(BaseTool[ReadClipboardInput, ReadClipboardOutput]):
    """Read bounded UTF-8 text from the local desktop clipboard."""

    def __init__(self, backend: DesktopBackend | None = None) -> None:
        self._backend = backend or Win32DesktopBackend()
        self._metadata = ToolMetadata(
            name="read_clipboard",
            description=(
                "Read bounded plain text from the Windows clipboard "
                "(requires privacy opt-in and per-operation approval; never auto-sent to cloud)."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=False,
            timeout_seconds=5.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ReadClipboardInput]:
        return ReadClipboardInput

    @property
    def output_model(self) -> type[ReadClipboardOutput]:
        return ReadClipboardOutput

    def _run_sync(self, params: ReadClipboardInput) -> ReadClipboardOutput:
        raw = self._backend.read_clipboard()
        truncated = len(raw) > params.max_chars
        text = raw[: params.max_chars] if truncated else raw
        return ReadClipboardOutput(text=text, char_count=len(text), truncated=truncated)

    async def execute(self, params: ReadClipboardInput) -> ReadClipboardOutput:
        return await asyncio.to_thread(self._run_sync, params)


class WriteClipboardTool(BaseTool[WriteClipboardInput, WriteClipboardOutput]):
    """Write UTF-8 text to the local desktop clipboard under approval."""

    def __init__(self, backend: DesktopBackend | None = None) -> None:
        self._backend = backend or Win32DesktopBackend()
        self._metadata = ToolMetadata(
            name="write_clipboard",
            description="Copy plain text to the Windows clipboard.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=5.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[WriteClipboardInput]:
        return WriteClipboardInput

    @property
    def output_model(self) -> type[WriteClipboardOutput]:
        return WriteClipboardOutput

    def _run_sync(self, params: WriteClipboardInput) -> WriteClipboardOutput:
        self._backend.write_clipboard(params.text)
        return WriteClipboardOutput(char_count=len(params.text), written=True)

    async def execute(self, params: WriteClipboardInput) -> WriteClipboardOutput:
        return await asyncio.to_thread(self._run_sync, params)


class SendKeyboardShortcutTool(BaseTool[SendKeyboardShortcutInput, SendKeyboardShortcutOutput]):
    """Send an allowlisted keyboard shortcut when desktop input is enabled."""

    def __init__(self, backend: DesktopBackend | None = None) -> None:
        self._backend = backend or Win32DesktopBackend()
        self._metadata = ToolMetadata(
            name="send_keyboard_shortcut",
            description="Send an allowlisted keyboard shortcut under policy and approval.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=5.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SendKeyboardShortcutInput]:
        return SendKeyboardShortcutInput

    @property
    def output_model(self) -> type[SendKeyboardShortcutOutput]:
        return SendKeyboardShortcutOutput

    def _run_sync(self, params: SendKeyboardShortcutInput) -> SendKeyboardShortcutOutput:
        normalized = normalize_shortcut_keys(params.keys)
        if normalized in BLOCKED_KEYBOARD_SHORTCUTS:
            raise ToolExecutionError(
                f"Keyboard shortcut '{'+'.join(normalized)}' is blocked for safety."
            )
        if normalized not in ALLOWED_KEYBOARD_SHORTCUTS:
            raise ToolExecutionError(
                f"Keyboard shortcut '{'+'.join(normalized)}' is not in the supported allowlist."
            )
        self._backend.send_keyboard_shortcut(normalized)
        return SendKeyboardShortcutOutput(
            shortcut="+".join(normalized),
            keys=normalized,
            sent=True,
        )

    async def execute(
        self,
        params: SendKeyboardShortcutInput,
    ) -> SendKeyboardShortcutOutput:
        return await asyncio.to_thread(self._run_sync, params)


class PerformMouseActionTool(BaseTool[PerformMouseActionInput, PerformMouseActionOutput]):
    """Perform a bounded mouse move, click, or scroll when desktop input is enabled."""

    def __init__(self, backend: DesktopBackend | None = None) -> None:
        self._backend = backend or Win32DesktopBackend()
        self._metadata = ToolMetadata(
            name="perform_mouse_action",
            description=(
                "Perform a bounded mouse move, click, double-click, right-click, or scroll."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=5.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[PerformMouseActionInput]:
        return PerformMouseActionInput

    @property
    def output_model(self) -> type[PerformMouseActionOutput]:
        return PerformMouseActionOutput

    def _run_sync(self, params: PerformMouseActionInput) -> PerformMouseActionOutput:
        v_left, v_top, v_width, v_height = _backend_screen_bounds(self._backend)
        if (
            params.x < v_left
            or params.y < v_top
            or params.x >= v_left + v_width
            or params.y >= v_top + v_height
        ):
            raise ToolExecutionError(
                f"Coordinates ({params.x}, {params.y}) are outside virtual screen bounds "
                f"({v_left}, {v_top}, {v_width}x{v_height})."
            )
        if params.action == "scroll" and params.scroll_delta == 0:
            raise ToolExecutionError("scroll action requires a non-zero scroll_delta.")
        self._backend.perform_mouse_action(
            action=params.action,
            x=params.x,
            y=params.y,
            scroll_delta=params.scroll_delta,
        )
        return PerformMouseActionOutput(
            action=params.action,
            x=params.x,
            y=params.y,
            scroll_delta=params.scroll_delta,
            performed=True,
        )

    async def execute(
        self,
        params: PerformMouseActionInput,
    ) -> PerformMouseActionOutput:
        return await asyncio.to_thread(self._run_sync, params)


class CaptureScreenshotTool(BaseTool[CaptureScreenshotInput, CaptureScreenshotOutput]):
    """Capture a PNG screenshot strictly into an approved directory."""

    def __init__(
        self,
        approved_directories: Sequence[Path] = (),
        *,
        backend: DesktopBackend | None = None,
    ) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._backend = backend or Win32DesktopBackend()
        self._metadata = ToolMetadata(
            name="capture_screenshot",
            description="Capture a PNG desktop screenshot into an approved directory.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CaptureScreenshotInput]:
        return CaptureScreenshotInput

    @property
    def output_model(self) -> type[CaptureScreenshotOutput]:
        return CaptureScreenshotOutput

    def _run_sync(self, params: CaptureScreenshotInput) -> CaptureScreenshotOutput:
        target = _resolve_approved_path(
            params.output_path,
            self._roots,
            must_exist=False,
        )
        if target.suffix.lower() != ".png":
            raise ToolExecutionError("Screenshot output_path must end with '.png'.")
        if target.exists():
            if target.is_dir():
                raise ToolExecutionError(f"Screenshot path '{target}' is a directory.")
            if not params.overwrite:
                raise ToolExecutionError(
                    f"Screenshot file '{target}' already exists and overwrite=False."
                )

        region_values = (
            params.region_left,
            params.region_top,
            params.region_width,
            params.region_height,
        )
        if any(v is not None for v in region_values) and not all(
            v is not None for v in region_values
        ):
            raise ToolExecutionError(
                "Partial screenshot region provided; specify all four region fields."
            )
        region = (
            (
                int(params.region_left),
                int(params.region_top),
                int(params.region_width),
                int(params.region_height),
            )
            if params.region_left is not None
            and params.region_top is not None
            and params.region_width is not None
            and params.region_height is not None
            else None
        )

        png_bytes, width, height = self._backend.capture_screenshot(region=region)
        _atomic_write_bytes(
            target,
            png_bytes,
            self._roots,
            overwrite=params.overwrite,
            create_parents=True,
        )
        return CaptureScreenshotOutput(
            output_path=str(target),
            width=width,
            height=height,
            bytes_written=len(png_bytes),
        )

    async def execute(self, params: CaptureScreenshotInput) -> CaptureScreenshotOutput:
        return await asyncio.to_thread(self._run_sync, params)


class SendDesktopNotificationTool(
    BaseTool[SendDesktopNotificationInput, SendDesktopNotificationOutput]
):
    """Send a local desktop notification via the active GUI or OS backend."""

    def __init__(self, backend: DesktopBackend | None = None) -> None:
        self._backend = backend or Win32DesktopBackend()
        self._metadata = ToolMetadata(
            name="send_desktop_notification",
            description="Display a local desktop notification to the user.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=5.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SendDesktopNotificationInput]:
        return SendDesktopNotificationInput

    @property
    def output_model(self) -> type[SendDesktopNotificationOutput]:
        return SendDesktopNotificationOutput

    def _run_sync(
        self,
        params: SendDesktopNotificationInput,
    ) -> SendDesktopNotificationOutput:
        delivered = self._backend.send_notification(
            title=params.title,
            message=params.message,
            level=params.level,
        )
        note = (
            None
            if delivered
            else "No desktop notification sink is attached; notification was not displayed."
        )
        return SendDesktopNotificationOutput(
            title=params.title,
            message=params.message,
            level=params.level,
            delivered=delivered,
            note=note,
        )

    async def execute(
        self,
        params: SendDesktopNotificationInput,
    ) -> SendDesktopNotificationOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_desktop_ops_tools(
    approved_directories: Sequence[Path] = (),
    *,
    backend: DesktopBackend | None = None,
) -> tuple[BaseTool, ...]:
    """Instantiate all 6 Windows desktop operation tools."""
    resolved = backend or Win32DesktopBackend()
    return (
        ReadClipboardTool(resolved),
        WriteClipboardTool(resolved),
        SendKeyboardShortcutTool(resolved),
        PerformMouseActionTool(resolved),
        CaptureScreenshotTool(approved_directories, backend=resolved),
        SendDesktopNotificationTool(resolved),
    )
