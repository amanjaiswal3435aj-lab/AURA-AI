"""Unit tests for Phase 7 desktop operations: clipboard, shortcuts, mouse, screen, alerts."""

from pathlib import Path

import pytest

from aura.agent import (
    ApprovalDecision,
    ApprovalRequest,
    PolicyConfig,
    PolicyEngine,
    ToolExecutor,
)
from aura.tools import (
    MouseAction,
    NotificationLevel,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolRegistry,
    create_desktop_ops_tools,
    encode_rgba_to_png,
)


class _AlwaysApprove:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="test_user",
        )


class _FakeDesktopBackend:
    """Deterministic in-memory desktop backend for safe headless testing."""

    def __init__(self, *, screen_size: tuple[int, int] = (1920, 1080)) -> None:
        self.clipboard = "initial clipboard"
        self.shortcuts: list[tuple[str, ...]] = []
        self.mouse_actions: list[tuple[str, int, int, int]] = []
        self.notifications: list[tuple[str, str, str]] = []
        self._screen_size = screen_size

    def read_clipboard(self) -> str:
        return self.clipboard

    def write_clipboard(self, text: str) -> None:
        self.clipboard = text

    def send_keyboard_shortcut(self, keys: tuple[str, ...]) -> None:
        self.shortcuts.append(keys)

    def get_screen_size(self) -> tuple[int, int]:
        return self._screen_size

    def perform_mouse_action(
        self,
        *,
        action: MouseAction,
        x: int,
        y: int,
        scroll_delta: int,
    ) -> None:
        self.mouse_actions.append((action, x, y, scroll_delta))

    def capture_screenshot(
        self,
        *,
        region: tuple[int, int, int, int] | None,
    ) -> tuple[bytes, int, int]:
        width, height = (region[2], region[3]) if region is not None else (4, 4)
        raw_bgra = b"\x10\x20\x30\xff" * (width * height)
        return encode_rgba_to_png(width, height, raw_bgra), width, height

    def send_notification(
        self,
        *,
        title: str,
        message: str,
        level: NotificationLevel,
    ) -> bool:
        self.notifications.append((title, message, level))
        return True


@pytest.mark.asyncio
async def test_clipboard_screenshot_and_notifications_respect_policy_and_directories(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "captures"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()

    backend = _FakeDesktopBackend()
    registry = ToolRegistry()
    for tool in create_desktop_ops_tools((approved,), backend=backend):
        registry.register(tool)

    executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(approved_directories=(approved,))),
        require_audit_for_protected=False,
    )
    approver = _AlwaysApprove()

    # Clipboard read is DENIED by default until explicitly opted in AND approved per operation.
    read_denied = await executor.execute(
        ToolInvocationRequest(tool_name="read_clipboard", arguments={"max_chars": 10}),
        approval_handler=approver,
    )
    assert read_denied.status is ToolExecutionStatus.DENIED

    clipboard_executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(approved_directories=(approved,), allow_clipboard_read=True)),
        require_audit_for_protected=False,
    )
    read_blocked = await clipboard_executor.execute(
        ToolInvocationRequest(tool_name="read_clipboard", arguments={"max_chars": 10})
    )
    assert read_blocked.status is ToolExecutionStatus.APPROVAL_REQUIRED

    read_res = await clipboard_executor.execute(
        ToolInvocationRequest(tool_name="read_clipboard", arguments={"max_chars": 10}),
        approval_handler=approver,
    )
    assert read_res.status is ToolExecutionStatus.SUCCEEDED
    assert read_res.output == {"text": "initial cl", "char_count": 10, "truncated": True}

    write_blocked = await executor.execute(
        ToolInvocationRequest(tool_name="write_clipboard", arguments={"text": "copied"})
    )
    assert write_blocked.status is ToolExecutionStatus.APPROVAL_REQUIRED

    write_ok = await executor.execute(
        ToolInvocationRequest(tool_name="write_clipboard", arguments={"text": "copied"}),
        approval_handler=approver,
    )
    assert write_ok.status is ToolExecutionStatus.SUCCEEDED
    assert backend.clipboard == "copied"

    # Screenshot outside approved dir -> DENIED; inside approved dir -> writes valid PNG.
    shot_denied = await executor.execute(
        ToolInvocationRequest(
            tool_name="capture_screenshot",
            arguments={"output_path": str(outside / "leak.png")},
        ),
        approval_handler=approver,
    )
    assert shot_denied.status is ToolExecutionStatus.DENIED

    shot_path = approved / "desktop.png"
    shot_ok = await executor.execute(
        ToolInvocationRequest(
            tool_name="capture_screenshot",
            arguments={
                "output_path": str(shot_path),
                "region_left": 10,
                "region_top": 20,
                "region_width": 8,
                "region_height": 6,
            },
        ),
        approval_handler=approver,
    )
    assert shot_ok.status is ToolExecutionStatus.SUCCEEDED
    assert shot_path.is_file()
    assert shot_path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    # Non-PNG extension rejected cleanly.
    bad_ext = await executor.execute(
        ToolInvocationRequest(
            tool_name="capture_screenshot",
            arguments={"output_path": str(approved / "desktop.jpg")},
        ),
        approval_handler=approver,
    )
    assert bad_ext.status is ToolExecutionStatus.FAILED

    # Desktop notification requires approval and forwards to backend cleanly.
    notif_ok = await executor.execute(
        ToolInvocationRequest(
            tool_name="send_desktop_notification",
            arguments={"title": "Build Done", "message": "All checks passed", "level": "info"},
        ),
        approval_handler=approver,
    )
    assert notif_ok.status is ToolExecutionStatus.SUCCEEDED
    assert backend.notifications == [("Build Done", "All checks passed", "info")]


@pytest.mark.asyncio
async def test_keyboard_shortcuts_and_mouse_actions_enforce_policy_allowlist_and_bounds(
    tmp_path: Path,
) -> None:
    backend = _FakeDesktopBackend(screen_size=(1280, 720))
    registry = ToolRegistry()
    for tool in create_desktop_ops_tools((tmp_path,), backend=backend):
        registry.register(tool)

    approver = _AlwaysApprove()

    # Disabled by default when allow_desktop_input=False.
    strict_executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(allow_desktop_input=False)),
    )
    denied_key = await strict_executor.execute(
        ToolInvocationRequest(
            tool_name="send_keyboard_shortcut",
            arguments={"keys": ["ctrl", "c"]},
        ),
        approval_handler=approver,
    )
    assert denied_key.status is ToolExecutionStatus.DENIED

    # Enabled with approval: allowlisted shortcut succeeds; OS-critical chord blocked.
    input_executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(allow_desktop_input=True)),
        require_audit_for_protected=False,
    )
    ok_key = await input_executor.execute(
        ToolInvocationRequest(
            tool_name="send_keyboard_shortcut",
            arguments={"keys": ["Control", "C"]},
        ),
        approval_handler=approver,
    )
    assert ok_key.status is ToolExecutionStatus.SUCCEEDED
    assert backend.shortcuts == [("ctrl", "c")]

    blocked_chord = await input_executor.execute(
        ToolInvocationRequest(
            tool_name="send_keyboard_shortcut",
            arguments={"keys": ["alt", "f4"]},
        ),
        approval_handler=approver,
    )
    assert blocked_chord.status is ToolExecutionStatus.FAILED

    # Mouse action inside display bounds succeeds; out-of-bounds fails cleanly.
    ok_click = await input_executor.execute(
        ToolInvocationRequest(
            tool_name="perform_mouse_action",
            arguments={"action": "click", "x": 400, "y": 300},
        ),
        approval_handler=approver,
    )
    assert ok_click.status is ToolExecutionStatus.SUCCEEDED
    assert backend.mouse_actions == [("click", 400, 300, 0)]

    oob_click = await input_executor.execute(
        ToolInvocationRequest(
            tool_name="perform_mouse_action",
            arguments={"action": "click", "x": 2000, "y": 300},
        ),
        approval_handler=approver,
    )
    assert oob_click.status is ToolExecutionStatus.FAILED
