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


_INPUT_KEYBOARD = 1
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
_VK_RETURN = 0x0D
_VK_SLASH = 0xBF
_VK_CONTROL = 0x11
_VK_L = 0x4C


class _KeyBdInput(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [("ki", _KeyBdInput)]


class _Input(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _InputUnion)]


def _send_vk(vk: int, *, ctrl: bool = False) -> None:
    if sys.platform != "win32":
        return
    user32 = ctypes.windll.user32
    events: list[_Input] = []
    if ctrl:
        events.append(
            _Input(
                type=_INPUT_KEYBOARD,
                u=_InputUnion(ki=_KeyBdInput(_VK_CONTROL, 0, 0, 0, None)),
            )
        )
    events.append(_Input(type=_INPUT_KEYBOARD, u=_InputUnion(ki=_KeyBdInput(vk, 0, 0, 0, None))))
    events.append(
        _Input(
            type=_INPUT_KEYBOARD,
            u=_InputUnion(ki=_KeyBdInput(vk, 0, _KEYEVENTF_KEYUP, 0, None)),
        )
    )
    if ctrl:
        events.append(
            _Input(
                type=_INPUT_KEYBOARD,
                u=_InputUnion(ki=_KeyBdInput(_VK_CONTROL, 0, _KEYEVENTF_KEYUP, 0, None)),
            )
        )
    arr = (_Input * len(events))(*events)
    user32.SendInput(len(events), arr, ctypes.sizeof(_Input))


def _send_unicode_text(text: str) -> None:
    if sys.platform != "win32" or not text:
        return
    user32 = ctypes.windll.user32
    events: list[_Input] = []
    for ch in text:
        code = ord(ch)
        events.append(
            _Input(
                type=_INPUT_KEYBOARD,
                u=_InputUnion(ki=_KeyBdInput(0, code, _KEYEVENTF_UNICODE, 0, None)),
            )
        )
        events.append(
            _Input(
                type=_INPUT_KEYBOARD,
                u=_InputUnion(
                    ki=_KeyBdInput(0, code, _KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP, 0, None)
                ),
            )
        )
    arr = (_Input * len(events))(*events)
    user32.SendInput(len(events), arr, ctypes.sizeof(_Input))


def try_uia_focus_and_type(hwnd: int | None, query: str, *, submit: bool = True) -> bool:
    """Attempt to locate a search edit control via optional uiautomation package and type."""
    if sys.platform != "win32" or not hwnd or not query.strip():
        return False
    try:
        import uiautomation as auto  # type: ignore[import-not-found]
    except Exception:
        return False

    try:
        root = auto.ControlFromHandle(hwnd)
        if root is None:
            return False
        edit = root.EditControl(searchDepth=8)
        if edit is None or not edit.Exists(0.2, 0.2):
            return False
        edit.SetFocus()
        value_pattern = edit.GetValuePattern()
        if value_pattern is not None:
            value_pattern.SetValue(query)
        else:
            edit.SendKeys("{Ctrl}a{Del}")
            edit.SendKeys(query)
        if submit:
            edit.SendKeys("{Enter}")
        return True
    except Exception:
        return False


def type_search_in_browser_window(
    *,
    hwnd: int | None,
    query: str,
    site_url: str | None = None,
    submit: bool = True,
) -> dict[str, Any]:
    """Focus browser window and type query into YouTube/search bar with UIA + shortcut fallback.

    Order:
      1. Bring HWND to foreground.
      2. Optional UI Automation EditControl focus + SetValue/SendKeys.
      3. Keyboard shortcut fallback ('/' for YouTube search bar, else Ctrl+L address bar).
      4. Caller can fall back to direct search results URL if method == 'url_fallback'.
    """
    cleaned = query.strip()
    if not cleaned:
        return {"typed": False, "method": "empty_query", "hwnd": hwnd}

    focused = focus_window_hwnd(hwnd)
    if not focused:
        return {"typed": False, "method": "url_fallback", "hwnd": hwnd}

    if try_uia_focus_and_type(hwnd, cleaned, submit=submit):
        return {"typed": True, "method": "uia_edit", "hwnd": hwnd}

    if sys.platform != "win32":
        return {"typed": False, "method": "url_fallback", "hwnd": hwnd}

    is_youtube = bool(site_url and "youtube.com" in site_url.lower())
    if is_youtube:
        _send_vk(_VK_SLASH, ctrl=False)
        _send_unicode_text(cleaned)
        if submit:
            _send_vk(_VK_RETURN, ctrl=False)
        return {"typed": True, "method": "shortcut_slash", "hwnd": hwnd}

    _send_vk(_VK_L, ctrl=True)
    _send_unicode_text(cleaned)
    if submit:
        _send_vk(_VK_RETURN, ctrl=False)
    return {"typed": True, "method": "shortcut_ctrl_l", "hwnd": hwnd}


def get_active_window_info(*, exclude_pid: int | None = None) -> dict[str, Any] | None:
    """Return foreground window HWND, PID, title, and executable name without changing focus."""
    if sys.platform != "win32":
        return None
    import logging

    log = logging.getLogger(__name__)
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        psapi = ctypes.windll.psapi

        hwnd = int(user32.GetForegroundWindow() or 0)
        if hwnd <= 0:
            return None
        hwnd_arg = wintypes.HWND(hwnd)

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd_arg, ctypes.byref(pid))
        pid_val = int(pid.value)
        if exclude_pid is not None and pid_val and pid_val == int(exclude_pid):
            return None

        length = int(user32.GetWindowTextLengthW(hwnd_arg))
        if length <= 0:
            return None
        title_buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd_arg, title_buf, length + 1)
        title = title_buf.value.strip()
        if not title:
            return None

        exe_name = ""
        if pid_val:
            proc_handle = kernel32.OpenProcess(0x0410, False, pid_val)
            if proc_handle:
                try:
                    exe_buf = ctypes.create_unicode_buffer(260)
                    if psapi.GetModuleBaseNameW(proc_handle, None, exe_buf, 260) > 0:
                        exe_name = exe_buf.value.strip()
                finally:
                    kernel32.CloseHandle(proc_handle)

        return {
            "hwnd": hwnd,
            "pid": pid_val,
            "title": title,
            "process_name": exe_name,
        }
    except Exception as exc:
        log.debug("Active-window lookup skipped: %s", exc)
        return None
