"""Unit tests for UIA and keyboard-shortcut fallback in window_focus.py."""

from __future__ import annotations

from unittest.mock import patch

from aura.agent import window_focus


def test_type_search_falls_back_to_url_when_not_focused() -> None:
    with patch.object(window_focus, "focus_window_hwnd", return_value=False):
        res = window_focus.type_search_in_browser_window(
            hwnd=1234,
            query="techno gamerz",
            site_url="https://www.youtube.com",
        )
    assert res == {"typed": False, "method": "url_fallback", "hwnd": 1234}


def test_type_search_uses_youtube_slash_shortcut_when_uia_unavailable() -> None:
    sent_vks: list[tuple[int, bool]] = []
    typed_texts: list[str] = []

    with (
        patch.object(window_focus, "focus_window_hwnd", return_value=True),
        patch.object(window_focus, "try_uia_focus_and_type", return_value=False),
        patch.object(window_focus.sys, "platform", "win32"),
        patch.object(
            window_focus,
            "_send_vk",
            side_effect=lambda vk, ctrl=False: sent_vks.append((vk, ctrl)),
        ),
        patch.object(
            window_focus,
            "_send_unicode_text",
            side_effect=lambda txt: typed_texts.append(txt),
        ),
    ):
        res = window_focus.type_search_in_browser_window(
            hwnd=777,
            query="techno gamerz",
            site_url="https://www.youtube.com",
            submit=True,
        )

    assert res == {"typed": True, "method": "shortcut_slash", "hwnd": 777}
    assert typed_texts == ["techno gamerz"]
    assert sent_vks == [
        (window_focus._VK_SLASH, False),
        (window_focus._VK_RETURN, False),
    ]


def test_get_active_window_info_returns_none_off_windows():
    from unittest.mock import patch

    with patch.object(window_focus.sys, "platform", "linux"):
        assert window_focus.get_active_window_info() is None


def test_get_active_window_info_excludes_self_and_reads_title_and_process():
    from types import SimpleNamespace
    from unittest.mock import patch

    closed = []

    def _get_pid(_hwnd, pid_ref):
        pid_ref._obj.value = 4242
        return 1

    def _get_text(_hwnd, buf, _size):
        buf.value = "main.py - VS Code"
        return len(buf.value)

    def _get_base_name(_proc, _mod, buf, _size):
        buf.value = "Code.exe"
        return len(buf.value)

    fake_windll = SimpleNamespace(
        user32=SimpleNamespace(
            GetForegroundWindow=lambda: 77,
            GetWindowThreadProcessId=_get_pid,
            GetWindowTextLengthW=lambda _hwnd: len("main.py - VS Code"),
            GetWindowTextW=_get_text,
        ),
        kernel32=SimpleNamespace(
            OpenProcess=lambda _access, _inherit, _pid: 123,
            CloseHandle=lambda handle: closed.append(handle),
        ),
        psapi=SimpleNamespace(GetModuleBaseNameW=_get_base_name),
    )

    with (
        patch.object(window_focus.sys, "platform", "win32"),
        patch.object(window_focus.ctypes, "windll", fake_windll, create=True),
    ):
        assert window_focus.get_active_window_info(exclude_pid=4242) is None
        info = window_focus.get_active_window_info(exclude_pid=9999)

    assert info == {
        "hwnd": 77,
        "pid": 4242,
        "title": "main.py - VS Code",
        "process_name": "Code.exe",
    }
    assert closed == [123]
