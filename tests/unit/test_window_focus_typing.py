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
