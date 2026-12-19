"""Unit tests for Phase 1 stateful SessionContext and SessionRegistry."""

from __future__ import annotations

from pathlib import Path

from aura.agent.session_context import SessionRegistry


def test_followup_search_reuses_active_youtube_session(tmp_path: Path) -> None:
    registry = SessionRegistry(storage_dir=tmp_path)
    ctx = registry.get_or_create("conv-1")
    ctx.record_browser_open(
        app_name="chrome.exe",
        url="https://www.youtube.com",
        title="YouTube",
        hwnd=123456,
        pid=4321,
    )
    registry.save(ctx)

    reloaded = SessionRegistry(storage_dir=tmp_path).get_or_create("conv-1")
    action = reloaded.build_followup_browser_action("search techno gamerz")

    assert action is not None
    assert action["tool_name"] == "launch_application"
    assert action["app_name"] == "chrome.exe"
    assert action["hwnd"] == 123456
    assert action["reuse_existing_window"] is True
    assert action["arguments"] == [
        "https://www.youtube.com/results?search_query=techno+gamerz"
    ]


def test_file_touch_deduplicates_and_caps_history() -> None:
    registry = SessionRegistry()
    ctx = registry.get_or_create("conv-2")
    for idx in range(25):
        ctx.record_file_touch(f"D:/proj/file_{idx % 5}.py", cwd="D:/proj")
    ctx.record_file_touch("D:/proj/file_0.py", cwd="D:/proj")

    assert len(ctx.recent_files) == 5
    assert ctx.recent_files[-1].endswith("file_0.py")
    assert ctx.last_cwd == str(Path("D:/proj"))
def test_followup_search_reuses_saved_session_without_new_launch(tmp_path: Path) -> None:
    registry = SessionRegistry(storage_dir=tmp_path)
    ctx = registry.get_or_create("conv-live")
    ctx.record_browser_open(
        app_name="chrome.exe",
        url="https://www.youtube.com",
        title="YouTube",
        hwnd=998877,
        pid=5544,
    )
    registry.save(ctx)

    loaded = SessionRegistry(storage_dir=tmp_path).get_or_create("conv-live")
    action = loaded.build_followup_browser_action("search for techno gamerz")

    assert action is not None
    assert action["hwnd"] == 998877
    assert action["reuse_existing_window"] is True
    assert action["arguments"] == [
        "https://www.youtube.com/results?search_query=techno+gamerz"
    ]
