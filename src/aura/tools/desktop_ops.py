"""Controlled Windows desktop operations: clipboard, shortcuts, mouse, screen, alerts."""

import asyncio
import ctypes
import struct
import sys
import zlib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field

from aura.tools.base import BaseTool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.file_management import _normalize_roots, _resolve_approved_path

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
        raise ToolExecutionError(
            "Keyboard shortcut must contain exactly one non-modifier key."
        )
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
    """Input model for an authorized mouse action within screen bounds."""

    action: MouseAction
    x: int = Field(ge=0, le=15360)
    y: int = Field(ge=0, le=8640)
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
    region_left: int | None = Field(default=None, ge=0)
    region_top: int | None = Field(default=None, ge=0)
    region_width: int | None = Field(default=None, ge=1, le=7680)
    region_height: int | None = Field(default=None, ge=1, le=4320)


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
        ("dx", ctypes.c_long),
        ("dy", ctypes.c_long),
        ("mouseData", ctypes.c_ulong),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", ctypes.c_ushort),
        ("wScan", ctypes.c_ushort),
        ("dwFlags", ctypes.c_ulong),
        ("time", ctypes.c_ulong),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT)]


class _INPUT(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ulong), ("union", _INPUT_UNION)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", ctypes.c_ulong),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", ctypes.c_ushort),
        ("biBitCount", ctypes.c_ushort),
        ("biCompression", ctypes.c_ulong),
        ("biSizeImage", ctypes.c_ulong),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", ctypes.c_ulong),
        ("biClrImportant", ctypes.c_ulong),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", ctypes.c_ulong * 3)]


class Win32DesktopBackend:
    """Native Windows desktop backend using ctypes user32/kernel32/gdi32."""

    def __init__(self, notification_sink: NotificationSink | None = None) -> None:
        self._notification_sink = notification_sink

    @staticmethod
    def _ensure_windows() -> None:
        if sys.platform != "win32":
            raise ToolExecutionError("Win32DesktopBackend requires Microsoft Windows.")

    def read_clipboard(self) -> str:
        self._ensure_windows()
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        if not user32.OpenClipboard(None):
            raise ToolExecutionError("Could not open Windows clipboard.")
        try:
            if not user32.IsClipboardFormatAvailable(_CF_UNICODETEXT):
                return ""
            handle = user32.GetClipboardData(_CF_UNICODETEXT)
            if not handle:
                return ""
            kernel32.GlobalLock.restype = ctypes.c_void_p
            ptr = kernel32.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                return ctypes.wstring_at(ptr)
            finally:
                kernel32.GlobalUnlock(handle)
        finally:
            user32.CloseClipboard()

    def write_clipboard(self, text: str) -> None:
        self._ensure_windows()
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        encoded = text.encode("utf-16-le") + b"\x00\x00"

        if not user32.OpenClipboard(None):
            raise ToolExecutionError("Could not open Windows clipboard.")
        try:
            user32.EmptyClipboard()
            kernel32.GlobalAlloc.restype = ctypes.c_void_p
            hglobal = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(encoded))
            if not hglobal:
                raise ToolExecutionError("Failed to allocate clipboard memory.")
            kernel32.GlobalLock.restype = ctypes.c_void_p
            ptr = kernel32.GlobalLock(hglobal)
            if not ptr:
                kernel32.GlobalFree(hglobal)
                raise ToolExecutionError("Failed to lock clipboard memory.")
            try:
                ctypes.memmove(ptr, encoded, len(encoded))
            finally:
                kernel32.GlobalUnlock(hglobal)
            if not user32.SetClipboardData(_CF_UNICODETEXT, hglobal):
                kernel32.GlobalFree(hglobal)
                raise ToolExecutionError("Failed to set clipboard text data.")
        finally:
            user32.CloseClipboard()

    def send_keyboard_shortcut(self, keys: tuple[str, ...]) -> None:
        self._ensure_windows()
        user32 = ctypes.windll.user32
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
        sent = user32.SendInput(len(inputs), ctypes.byref(array), ctypes.sizeof(_INPUT))
        if sent != len(inputs):
            raise ToolExecutionError("Windows rejected part of the keyboard input sequence.")

    def get_screen_size(self) -> tuple[int, int]:
        self._ensure_windows()
        user32 = ctypes.windll.user32
        width = max(1, int(user32.GetSystemMetrics(0)))
        height = max(1, int(user32.GetSystemMetrics(1)))
        return width, height

    def perform_mouse_action(
        self,
        *,
        action: MouseAction,
        x: int,
        y: int,
        scroll_delta: int,
    ) -> None:
        self._ensure_windows()
        user32 = ctypes.windll.user32
        user32.SetCursorPos(int(x), int(y))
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
                            mouseData=ctypes.c_ulong(scroll_delta & 0xFFFFFFFF).value,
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
            user32.SendInput(len(events), ctypes.byref(arr), ctypes.sizeof(_INPUT))

    def capture_screenshot(
        self,
        *,
        region: tuple[int, int, int, int] | None,
    ) -> tuple[bytes, int, int]:
        self._ensure_windows()
        screen_w, screen_h = self.get_screen_size()
        if region is None:
            left, top, width, height = 0, 0, screen_w, screen_h
        else:
            left, top, width, height = region
            if left + width > screen_w or top + height > screen_h:
                raise ToolExecutionError(
                    f"Screenshot region exceeds primary display bounds ({screen_w}x{screen_h})."
                )

        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        hdc_screen = user32.GetDC(None)
        if not hdc_screen:
            raise ToolExecutionError("Could not acquire screen device context.")
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, width, height)
        try:
            old_obj = gdi32.SelectObject(hdc_mem, hbmp)
            try:
                if not gdi32.BitBlt(hdc_mem, 0, 0, width, height, hdc_screen, left, top, _SRCCOPY):
                    raise ToolExecutionError("Screen BitBlt capture failed.")
                bmi = _BITMAPINFO()
                bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
                bmi.bmiHeader.biWidth = width
                bmi.bmiHeader.biHeight = -height  # top-down DIB
                bmi.bmiHeader.biPlanes = 1
                bmi.bmiHeader.biBitCount = 32
                bmi.bmiHeader.biCompression = _BI_RGB
                buf = ctypes.create_string_buffer(width * height * 4)
                lines = gdi32.GetDIBits(
                    hdc_mem,
                    hbmp,
                    0,
                    height,
                    buf,
                    ctypes.byref(bmi),
                    _DIB_RGB_COLORS,
                )
                if lines != height:
                    raise ToolExecutionError("Failed to read captured screen pixels.")
                return encode_rgba_to_png(width, height, buf.raw), width, height
            finally:
                gdi32.SelectObject(hdc_mem, old_obj)
        finally:
            gdi32.DeleteObject(hbmp)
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
        if sys.platform == "win32":
            ctypes.windll.user32.MessageBeep(0x00000040)
            return True
        return False


class ReadClipboardTool(BaseTool[ReadClipboardInput, ReadClipboardOutput]):
    """Read bounded UTF-8 text from the local desktop clipboard."""

    def __init__(self, backend: DesktopBackend | None = None) -> None:
        self._backend = backend or Win32DesktopBackend()
        self._metadata = ToolMetadata(
            name="read_clipboard",
            description="Read plain text currently stored on the Windows clipboard.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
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


class SendKeyboardShortcutTool(
    BaseTool[SendKeyboardShortcutInput, SendKeyboardShortcutOutput]
):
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


class PerformMouseActionTool(
    BaseTool[PerformMouseActionInput, PerformMouseActionOutput]
):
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
        screen_w, screen_h = self._backend.get_screen_size()
        if params.x >= screen_w or params.y >= screen_h:
            raise ToolExecutionError(
                f"Coordinates ({params.x}, {params.y}) are outside screen bounds "
                f"({screen_w}x{screen_h})."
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


class CaptureScreenshotTool(
    BaseTool[CaptureScreenshotInput, CaptureScreenshotOutput]
):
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
        if target.exists() and not params.overwrite:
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
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(png_bytes)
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
        return SendDesktopNotificationOutput(
            title=params.title,
            message=params.message,
            level=params.level,
            delivered=delivered,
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
