"""Windows foreground-focus and browser-reuse helpers for virtual-human sessions."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import Any


def find_browser_hwnd(app_name: str, title_hint: str | None = None) -> int | None:
    """Return a visible top-level window HWND matching the browser process/title."""
    if sys.platform != "win32":
        return None

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi

    target_exe = app_name.lower()
    hint_lower = (title_hint or "").lower()
    matched: list[tuple[int, int]] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_proc(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True

        title_buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title_buf, length + 1)
        title = title_buf.value.lower()

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return True

        proc_handle = kernel32.OpenProcess(0x0410, False, pid.value)
        exe_name = ""
        if proc_handle:
            try:
                exe_buf = ctypes.create_unicode_buffer(260)
                if psapi.GetModuleBaseNameW(proc_handle, None, exe_buf, 260) > 0:
                    exe_name = exe_buf.value.lower()
            finally:
                kernel32.CloseHandle(proc_handle)

        if exe_name == target_exe:
            score = 2 if (hint_lower and hint_lower in title) else 1
            matched.append((score, int(hwnd)))
        return True

    user32.EnumWindows(_enum_proc, 0)
    if not matched:
        return None
    matched.sort(reverse=True)
    return matched[0][1]


def focus_window_hwnd(hwnd: int | None) -> bool:
    """Restore and bring a Win32 window to the foreground if valid."""
    if sys.platform != "win32" or not hwnd:
        return False
    user32 = ctypes.windll.user32
    if not user32.IsWindow(hwnd):
        return False
    sw_restore = 9
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, sw_restore)
    return bool(user32.SetForegroundWindow(hwnd))


def resolve_or_focus_browser_hwnd(
    *,
    app_name: str,
    stored_hwnd: int | None = None,
    title_hint: str | None = None,
) -> dict[str, Any]:
    """Focus a stored browser HWND if alive, else locate a matching browser window."""
    if focus_window_hwnd(stored_hwnd):
        return {"focused": True, "hwnd": stored_hwnd, "source": "session"}
    discovered = find_browser_hwnd(app_name, title_hint=title_hint)
    if discovered is not None and focus_window_hwnd(discovered):
        return {"focused": True, "hwnd": discovered, "source": "discovered"}
    return {"focused": False, "hwnd": None, "source": "none"}
