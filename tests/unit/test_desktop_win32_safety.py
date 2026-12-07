"""Security, ctypes ABI, GDI leak, and Windows smoke tests for S2.3-S2.6."""

import ctypes
import os
import sys
from pathlib import Path

import pytest

from aura.tools import (
    CaptureScreenshotInput,
    CaptureScreenshotTool,
    PerformMouseActionInput,
    PerformMouseActionTool,
    ToolExecutionError,
    Win32DesktopBackend,
    encode_rgba_to_png,
)
from aura.tools.desktop_ops import (
    _BI_RGB,
    _BITMAPINFO,
    _BITMAPINFOHEADER,
    _DIB_RGB_COLORS,
    _HGDI_ERROR,
    _INPUT,
    _get_current_process_gdi_count,
    _get_win32_desktop_apis,
)


class _FakeWin32ClipboardAPIs:
    """Deterministic fake Win32 user32/kernel32 harness to verify clipboard memory ownership."""

    def __init__(self, *, fail_set_data: bool = False, read_bytes: bytes = b"") -> None:
        self.fail_set_data = fail_set_data
        self.open_count = 0
        self.close_count = 0
        self.empty_count = 0
        self.lock_count = 0
        self.unlock_count = 0
        self.freed_handles: list[int] = []
        self.transferred_handles: list[int] = []
        self._next_handle = 100
        self._buffers: dict[int, ctypes.Array[ctypes.c_char]] = {}
        self._read_handle: int | None = None
        if read_bytes:
            buf = ctypes.create_string_buffer(read_bytes, len(read_bytes))
            self._read_handle = 1
            self._buffers[1] = buf

    # user32 surface
    def OpenClipboard(self, _hwnd) -> int:
        self.open_count += 1
        return 1

    def CloseClipboard(self) -> int:
        self.close_count += 1
        return 1

    def EmptyClipboard(self) -> int:
        self.empty_count += 1
        return 1

    def IsClipboardFormatAvailable(self, _fmt: int) -> int:
        return 1 if self._read_handle is not None else 0

    def GetClipboardData(self, _fmt: int) -> int:
        return self._read_handle or 0

    def SetClipboardData(self, _fmt: int, hglobal: int) -> int:
        if self.fail_set_data:
            return 0
        self.transferred_handles.append(hglobal)
        return hglobal

    # kernel32 surface
    def GlobalAlloc(self, _flags: int, size: int) -> int:
        self._next_handle += 1
        handle = self._next_handle
        self._buffers[handle] = ctypes.create_string_buffer(size)
        return handle

    def GlobalLock(self, handle: int) -> int:
        self.lock_count += 1
        buf = self._buffers.get(handle)
        return ctypes.addressof(buf) if buf is not None else 0

    def GlobalUnlock(self, _handle: int) -> int:
        self.unlock_count += 1
        return 1

    def GlobalFree(self, handle: int) -> int:
        self.freed_handles.append(handle)
        self._buffers.pop(handle, None)
        return 0

    def GlobalSize(self, handle: int) -> int:
        buf = self._buffers.get(handle)
        return len(buf) if buf is not None else 0


class _MultiMonitorFakeBackend:
    """Fake backend with a left-side secondary monitor (negative virtual coordinates)."""

    def __init__(self) -> None:
        self.mouse_calls: list[tuple[str, int, int, int]] = []
        self.captured_regions: list[tuple[int, int, int, int] | None] = []

    def read_clipboard(self) -> str:
        return ""

    def write_clipboard(self, text: str) -> None:
        return None

    def send_keyboard_shortcut(self, keys: tuple[str, ...]) -> None:
        return None

    def get_virtual_screen_bounds(self) -> tuple[int, int, int, int]:
        return (-1920, -100, 3840, 1180)

    def get_screen_size(self) -> tuple[int, int]:
        return (3840, 1180)

    def perform_mouse_action(self, *, action, x: int, y: int, scroll_delta: int) -> None:
        self.mouse_calls.append((action, x, y, scroll_delta))

    def capture_screenshot(self, *, region):
        self.captured_regions.append(region)
        w, h = (region[2], region[3]) if region is not None else (4, 4)
        return encode_rgba_to_png(w, h, b"\x20\x40\x60\xff" * (w * h)), w, h

    def send_notification(self, **kwargs) -> bool:
        return True


def test_clipboard_memory_ownership_cleanup_and_bounded_reads() -> None:
    # 1. On SetClipboardData success: Windows owns handle -> GlobalFree MUST NOT be called.
    ok_api = _FakeWin32ClipboardAPIs(fail_set_data=False)
    backend_ok = Win32DesktopBackend(apis_provider=lambda: (ok_api, ok_api, ok_api))
    backend_ok.write_clipboard("hello aura")
    assert ok_api.open_count == 1
    assert ok_api.close_count == 1
    assert ok_api.lock_count == 1
    assert ok_api.unlock_count == 1
    assert len(ok_api.transferred_handles) == 1
    assert ok_api.freed_handles == []

    # 2. On SetClipboardData failure: caller still owns handle -> GlobalFree MUST be called.
    fail_api = _FakeWin32ClipboardAPIs(fail_set_data=True)
    backend_fail = Win32DesktopBackend(apis_provider=lambda: (fail_api, fail_api, fail_api))
    with pytest.raises(ToolExecutionError, match="Failed to set clipboard"):
        backend_fail.write_clipboard("will fail")
    assert fail_api.open_count == 1
    assert fail_api.close_count == 1
    assert fail_api.lock_count == 1
    assert fail_api.unlock_count == 1
    assert len(fail_api.freed_handles) == 1

    # 3. Unterminated UTF-16 clipboard buffer is safely bounded by GlobalSize without over-reading.
    unterminated = "SAFE_CLIP".encode("utf-16-le")
    read_api = _FakeWin32ClipboardAPIs(read_bytes=unterminated)
    backend_read = Win32DesktopBackend(apis_provider=lambda: (read_api, read_api, read_api))
    assert backend_read.read_clipboard() == "SAFE_CLIP"
    assert read_api.unlock_count == 1
    assert read_api.close_count == 1


@pytest.mark.asyncio
async def test_multi_monitor_negative_virtual_coordinates_validated_cleanly(
    tmp_path: Path,
) -> None:
    backend = _MultiMonitorFakeBackend()
    mouse_tool = PerformMouseActionTool(backend=backend)
    shot_tool = CaptureScreenshotTool((tmp_path,), backend=backend)

    # Negative coordinates inside (-1920, -100, 3840x1180) are permitted.
    ok_move = await mouse_tool.execute(PerformMouseActionInput(action="move", x=-1200, y=-50))
    assert ok_move.performed is True
    assert backend.mouse_calls == [("move", -1200, -50, 0)]

    # Coordinates outside virtual screen bounds fail cleanly.
    with pytest.raises(ToolExecutionError, match="outside virtual screen bounds"):
        await mouse_tool.execute(PerformMouseActionInput(action="move", x=-2000, y=0))

    # Screenshot on negative-coordinate secondary monitor succeeds and writes valid PNG.
    shot_out = tmp_path / "left_monitor.png"
    res = await shot_tool.execute(
        CaptureScreenshotInput(
            output_path=str(shot_out),
            region_left=-1000,
            region_top=-50,
            region_width=8,
            region_height=6,
        )
    )
    assert res.width == 8
    assert res.height == 6
    assert shot_out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert backend.captured_regions == [(-1000, -50, 8, 6)]


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows ctypes and GDI checks")
def test_win32_desktop_ctypes_signatures_abi_and_gdi_zero_leak() -> None:
    user32, kernel32, gdi32 = _get_win32_desktop_apis()

    # 1. Verify exact 64-bit Windows INPUT structure size (40 bytes on x64).
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(_INPUT) == 40
    assert ctypes.sizeof(_BITMAPINFOHEADER) == 40

    # 2. Verify explicit argtypes & restype on all critical Win32 APIs.
    for mod, names in (
        (
            user32,
            (
                "OpenClipboard",
                "CloseClipboard",
                "EmptyClipboard",
                "IsClipboardFormatAvailable",
                "GetClipboardData",
                "SetClipboardData",
                "SendInput",
                "GetSystemMetrics",
                "SetCursorPos",
                "GetDC",
                "ReleaseDC",
                "GetGuiResources",
            ),
        ),
        (
            kernel32,
            (
                "GlobalAlloc",
                "GlobalLock",
                "GlobalUnlock",
                "GlobalFree",
                "GlobalSize",
                "GetCurrentProcess",
            ),
        ),
        (
            gdi32,
            (
                "CreateCompatibleDC",
                "CreateCompatibleBitmap",
                "CreateDIBSection",
                "SelectObject",
                "BitBlt",
                "GetDIBits",
                "GdiFlush",
                "DeleteObject",
                "DeleteDC",
            ),
        ),
    ):
        for name in names:
            fn = getattr(mod, name)
            assert fn.argtypes is not None, f"{name} missing argtypes"
            assert fn.restype is not None, f"{name} missing restype"

    # 3. Verify live DPI-aware virtual screen bounds on Windows 11.
    backend = Win32DesktopBackend()
    v_left, v_top, v_width, v_height = backend.get_virtual_screen_bounds()
    assert v_width >= 320
    assert v_height >= 240
    assert isinstance(v_left, int) and isinstance(v_top, int)

    # 4. Verify zero GDI handle leaks across 25 isolated offscreen DIB-section cycles.
    baseline_gdi = _get_current_process_gdi_count()
    for _ in range(25):
        hdc_mem = gdi32.CreateCompatibleDC(None)
        assert hdc_mem
        hbmp = None
        try:
            bmi = _BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = 16
            bmi.bmiHeader.biHeight = -16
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
            assert hbmp and bits_ptr.value
            old_obj = gdi32.SelectObject(hdc_mem, hbmp)
            assert old_obj and old_obj != _HGDI_ERROR
            try:
                gdi32.GdiFlush()
            finally:
                gdi32.SelectObject(hdc_mem, old_obj)
            raw_pixels = ctypes.string_at(bits_ptr.value, 16 * 16 * 4)
            png = encode_rgba_to_png(16, 16, raw_pixels)
            assert png.startswith(b"\x89PNG\r\n\x1a\n")
        finally:
            if hbmp:
                gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(hdc_mem)

    after_gdi = _get_current_process_gdi_count()
    assert after_gdi == baseline_gdi, f"GDI handle leak detected: {baseline_gdi} -> {after_gdi}"


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("AURA_ENABLE_WINDOWS_SCREENSHOT_TEST") != "1",
    reason="Real Windows screenshot smoke test requires AURA_ENABLE_WINDOWS_SCREENSHOT_TEST=1",
)
def test_opt_in_real_windows_screenshot_smoke_and_zero_gdi_leak(tmp_path: Path) -> None:
    """Explicitly enabled live Windows 11 screenshot smoke test (isolated to tmp_path)."""
    backend = Win32DesktopBackend()
    v_left, v_top, v_width, v_height = backend.get_virtual_screen_bounds()
    w = min(32, v_width)
    h = min(32, v_height)

    baseline_gdi = _get_current_process_gdi_count()
    png_bytes, got_w, got_h = backend.capture_screenshot(region=(v_left, v_top, w, h))
    after_gdi = _get_current_process_gdi_count()

    assert got_w == w and got_h == h
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert after_gdi == baseline_gdi

    out_file = tmp_path / "smoke.png"
    out_file.write_bytes(png_bytes)
    assert out_file.stat().st_size > 32
