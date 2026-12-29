"""Section 1.4 stabilization regression tests for DesktopPreferences persistence."""

from __future__ import annotations

import concurrent.futures
import json
import os
from pathlib import Path

import pytest

from aura.ui.theme import ThemeMode
from aura.ui.widgets.settings_page import (
    DESKTOP_PREFERENCES_FILENAME,
    DesktopPreferences,
    load_desktop_preferences,
    save_desktop_preferences,
)


def test_save_preferences_fsyncs_before_atomic_replace_and_leaves_no_temp_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pref_path = tmp_path / DESKTOP_PREFERENCES_FILENAME
    events: list[str] = []
    real_fsync = os.fsync
    real_replace = os.replace

    def _spy_fsync(fd: int) -> None:
        events.append("fsync")
        real_fsync(fd)

    def _spy_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", _spy_fsync)
    monkeypatch.setattr(os, "replace", _spy_replace)

    prefs = DesktopPreferences(
        theme_mode=ThemeMode.LIGHT,
        default_workspace_mode="agent",
        notifications_enabled=False,
        minimize_to_tray=True,
        health_poll_interval_seconds=45.0,
        health_alert_cooldown_seconds=120.0,
        active_window_perception_enabled=True,
    )
    save_desktop_preferences(pref_path, prefs)

    assert events == ["fsync", "replace"]
    assert [p.name for p in tmp_path.iterdir()] == [DESKTOP_PREFERENCES_FILENAME]
    assert load_desktop_preferences(pref_path) == prefs


def test_save_preferences_retries_transient_windows_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pref_path = tmp_path / DESKTOP_PREFERENCES_FILENAME
    real_replace = os.replace
    attempts = 0

    def _flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("Simulated Windows file lock")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _flaky_replace)

    prefs = DesktopPreferences(theme_mode=ThemeMode.LIGHT, minimize_to_tray=True)
    save_desktop_preferences(pref_path, prefs)

    assert attempts == 3
    assert load_desktop_preferences(pref_path) == prefs
    assert [p.name for p in tmp_path.iterdir()] == [DESKTOP_PREFERENCES_FILENAME]


def test_save_preferences_preserves_existing_file_and_cleans_temp_on_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pref_path = tmp_path / DESKTOP_PREFERENCES_FILENAME
    original = DesktopPreferences(theme_mode=ThemeMode.LIGHT, minimize_to_tray=True)
    save_desktop_preferences(pref_path, original)

    def _abort_replace(_src: str | os.PathLike[str], _dst: str | os.PathLike[str]) -> None:
        raise KeyboardInterrupt("Simulated abrupt exit")

    monkeypatch.setattr(os, "replace", _abort_replace)

    with pytest.raises(KeyboardInterrupt):
        save_desktop_preferences(pref_path, DesktopPreferences(theme_mode=ThemeMode.DARK))

    assert [p.name for p in tmp_path.iterdir()] == [DESKTOP_PREFERENCES_FILENAME]
    assert load_desktop_preferences(pref_path) == original


def test_save_preferences_rejects_nan_without_corrupting_existing_file(tmp_path: Path) -> None:
    pref_path = tmp_path / DESKTOP_PREFERENCES_FILENAME
    original = DesktopPreferences(theme_mode=ThemeMode.LIGHT)
    save_desktop_preferences(pref_path, original)

    bad = DesktopPreferences(health_poll_interval_seconds=float("nan"))
    with pytest.raises(ValueError):
        save_desktop_preferences(pref_path, bad)

    assert [p.name for p in tmp_path.iterdir()] == [DESKTOP_PREFERENCES_FILENAME]
    assert load_desktop_preferences(pref_path) == original


@pytest.mark.parametrize(
    "payload",
    [
        b'{"theme_mode": "light", ',
        b"",
        b'["not", "an", "object"]',
        b"null",
        b"\x00\xff\xfe\x80\x81\x00corrupt",
    ],
)
def test_load_preferences_returns_none_on_corrupt_or_truncated_files(
    tmp_path: Path,
    payload: bytes,
) -> None:
    pref_path = tmp_path / DESKTOP_PREFERENCES_FILENAME
    pref_path.write_bytes(payload)
    assert load_desktop_preferences(pref_path) is None


def test_load_preferences_handles_utf8_bom_string_booleans_and_fail_closed_perception(
    tmp_path: Path,
) -> None:
    pref_path = tmp_path / DESKTOP_PREFERENCES_FILENAME
    bom_payload = (
        b"\xef\xbb\xbf"
        b'{"theme_mode": "light", "notifications_enabled": "false", '
        b'"minimize_to_tray": "false", "active_window_perception_enabled": "true", '
        b'"health_poll_interval_seconds": -50, "health_alert_cooldown_seconds": "NaN"}'
    )
    pref_path.write_bytes(bom_payload)

    loaded = load_desktop_preferences(pref_path)
    assert loaded is not None
    assert loaded.theme_mode is ThemeMode.LIGHT
    assert loaded.notifications_enabled is False
    assert loaded.minimize_to_tray is False
    assert loaded.active_window_perception_enabled is False
    assert loaded.health_poll_interval_seconds == 0.0
    assert loaded.health_alert_cooldown_seconds == 300.0


def test_concurrent_save_and_load_preferences_stress(tmp_path: Path) -> None:
    pref_path = tmp_path / DESKTOP_PREFERENCES_FILENAME
    prefs_a = DesktopPreferences(theme_mode=ThemeMode.DARK, minimize_to_tray=False)
    prefs_b = DesktopPreferences(theme_mode=ThemeMode.LIGHT, minimize_to_tray=True)
    save_desktop_preferences(pref_path, prefs_a)

    def _worker(tid: int) -> int:
        chosen = prefs_a if tid % 2 == 0 else prefs_b
        for _ in range(25):
            save_desktop_preferences(pref_path, chosen)
            loaded = load_desktop_preferences(pref_path)
            assert loaded in {prefs_a, prefs_b}
        return 25

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        totals = [fut.result() for fut in [pool.submit(_worker, t) for t in range(6)]]

    assert sum(totals) == 150
    assert [p.name for p in tmp_path.iterdir()] == [DESKTOP_PREFERENCES_FILENAME]
    parsed = json.loads(pref_path.read_text(encoding="utf-8"))
    assert parsed["theme_mode"] in {"dark", "light"}
