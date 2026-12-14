"""Unit tests for workspace_ops: window snapping, saved layouts, and clipboard screenshots."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.workspace_ops import (
    CapturedWindowRect,
    CaptureResultSnapshot,
    CaptureScreenToClipboardInput,
    compute_snap_rect,
    create_workspace_ops_tools,
)


class FakeWorkspaceBackend:
    def __init__(self) -> None:
        self.windows: dict[int, CapturedWindowRect] = {
            101: CapturedWindowRect(
                101, "notepad.exe", "Notes - Notepad", 50, 50, 600, 500, "normal"
            ),
            202: CapturedWindowRect(
                202, "Code.exe", "AURA - VS Code", 100, 100, 1200, 800, "normal"
            ),
        }
        self.last_capture: dict | None = None

    def snap_window(
        self,
        *,
        preset: str,
        app_name: str | None,
        title_contains: str | None,
        hwnd: int | None,
        protected_processes: frozenset[str],
    ) -> CapturedWindowRect:
        _ = (title_contains, protected_processes)
        target = self.windows[hwnd] if hwnd in self.windows else self.windows[101]
        if app_name:
            for w in self.windows.values():
                if app_name.lower().removesuffix(".exe") == w.process_name.lower().removesuffix(
                    ".exe"
                ):
                    target = w
                    break
        x, y, w_px, h_px = compute_snap_rect((0, 0, 1920, 1040), preset)
        updated = CapturedWindowRect(
            target.hwnd,
            target.process_name,
            target.title,
            x,
            y,
            w_px,
            h_px,
            "maximized" if preset == "maximize" else "normal",
        )
        self.windows[target.hwnd] = updated
        return updated

    def list_open_windows(self, *, include_minimized: bool) -> tuple[CapturedWindowRect, ...]:
        return tuple(
            w for w in self.windows.values() if include_minimized or w.state != "minimized"
        )

    def apply_window_placement(
        self,
        hwnd: int,
        *,
        x: int,
        y: int,
        width: int,
        height: int,
        state: str,
    ) -> CapturedWindowRect:
        old = self.windows[hwnd]
        updated = CapturedWindowRect(
            old.hwnd, old.process_name, old.title, x, y, width, height, state
        )
        self.windows[hwnd] = updated
        return updated

    def capture_screen(
        self,
        *,
        mode: str,
        region: tuple[int, int, int, int] | None,
        copy_to_clipboard: bool,
        output_path: Path | None,
        overwrite: bool,
    ) -> CaptureResultSnapshot:
        self.last_capture = {
            "mode": mode,
            "region": region,
            "copy_to_clipboard": copy_to_clipboard,
            "output_path": str(output_path) if output_path else None,
            "overwrite": overwrite,
        }
        w_px, h_px = (region[2], region[3]) if region else (1920, 1080)
        return CaptureResultSnapshot(
            mode=mode,
            width=w_px,
            height=h_px,
            copied_to_clipboard=copy_to_clipboard,
            output_path=str(output_path) if output_path else None,
            bytes_written=4096 if output_path else 0,
            window_title="AURA - VS Code" if mode == "active_window" else None,
        )


def test_compute_snap_rect_presets() -> None:
    work = (0, 0, 1920, 1040)
    assert compute_snap_rect(work, "left_half") == (0, 0, 960, 1040)
    assert compute_snap_rect(work, "right_half") == (960, 0, 960, 1040)
    assert compute_snap_rect(work, "top_left") == (0, 0, 960, 520)
    assert compute_snap_rect(work, "bottom_right") == (960, 520, 960, 520)


@pytest.mark.asyncio
async def test_workspace_ops_snap_layouts_capture_and_policy(tmp_path: Path) -> None:
    backend = FakeWorkspaceBackend()
    layouts_file = tmp_path / "window_layouts.json"
    tools = {
        t.metadata.name: t
        for t in create_workspace_ops_tools(
            approved_directories=(tmp_path,),
            layouts_file=layouts_file,
            protected_processes=("explorer.exe",),
            backend=backend,
        )
    }
    assert len(tools) == 5

    # Save layout -> snap window -> restore layout
    saved = await tools["save_window_layout"].execute(
        tools["save_window_layout"].input_model(layout_name="coding")
    )
    assert saved.window_count == 2

    listed = await tools["list_window_layouts"].execute(tools["list_window_layouts"].input_model())
    assert listed.count == 1 and listed.layouts[0].name == "coding"

    snapped = await tools["snap_window"].execute(
        tools["snap_window"].input_model(preset="left_half", app_name="notepad")
    )
    assert snapped.window.x == 0 and snapped.window.width == 960

    restored = await tools["restore_window_layout"].execute(
        tools["restore_window_layout"].input_model(layout_name="coding")
    )
    assert restored.restored_count == 2 and backend.windows[101].x == 50

    # Active-window clipboard screenshot + region PNG capture
    cap1 = await tools["capture_screen_to_clipboard"].execute(
        tools["capture_screen_to_clipboard"].input_model(
            mode="active_window", copy_to_clipboard=True
        )
    )
    assert cap1.copied_to_clipboard is True and cap1.window_title == "AURA - VS Code"

    out_png = tmp_path / "region.png"
    cap2 = await tools["capture_screen_to_clipboard"].execute(
        tools["capture_screen_to_clipboard"].input_model(
            mode="region",
            copy_to_clipboard=True,
            output_path=str(out_png),
            region_left=10,
            region_top=20,
            region_width=400,
            region_height=300,
        )
    )
    assert cap2.width == 400 and cap2.height == 300 and cap2.bytes_written == 4096

    # Region mode without coords fails validation
    with pytest.raises(ValidationError):
        CaptureScreenToClipboardInput(mode="region", copy_to_clipboard=True)

    # Policy checks
    policy = PolicyEngine(
        PolicyConfig(
            approved_directories=(tmp_path,),
            allowed_applications=frozenset({"notepad", "notepad.exe"}),
        )
    )
    assert (
        policy.evaluate(tools["list_window_layouts"].metadata).decision is PolicyDecisionKind.ALLOW
    )
    assert (
        policy.evaluate(
            tools["snap_window"].metadata, {"preset": "left_half", "app_name": "notepad"}
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
    assert (
        policy.evaluate(
            tools["snap_window"].metadata, {"preset": "left_half", "app_name": "cmd.exe"}
        ).decision
        is PolicyDecisionKind.DENY
    )
