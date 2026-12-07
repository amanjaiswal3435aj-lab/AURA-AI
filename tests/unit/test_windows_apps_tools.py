"""Unit tests for Phase 7 Windows application, window, and UI control tools."""

import pytest

from aura.agent import (
    ApprovalDecision,
    ApprovalRequest,
    PolicyConfig,
    PolicyEngine,
    ToolExecutor,
)
from aura.tools import (
    InstalledAppInfo,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolRegistry,
    UIControlAction,
    WindowAction,
    WindowInfo,
    create_windows_app_tools,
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


class _FakeWindowsAppBackend:
    """Deterministic in-memory Windows app backend for safe headless testing."""

    def __init__(self) -> None:
        self.launched: list[tuple[str, tuple[str, ...]]] = []
        self.activated_hwnds: list[int] = []
        self.closed_apps: list[tuple[str, bool]] = []
        self.ui_actions: list[tuple[int, str, str, str | None]] = []
        self._apps = (
            InstalledAppInfo(
                app_name="notepad.exe",
                display_name="Notepad",
                executable_path="C:\\Windows\\System32\\notepad.exe",
                source="system_path",
            ),
            InstalledAppInfo(
                app_name="code.exe",
                display_name="Visual Studio Code",
                executable_path="C:\\Users\\Dev\\AppData\\Local\\Programs\\VSCode\\Code.exe",
                source="registry:HKCU",
            ),
        )
        self._windows: dict[int, WindowInfo] = {
            1001: WindowInfo(
                hwnd=1001,
                title="Untitled - Notepad",
                pid=4001,
                process_name="notepad.exe",
                is_visible=True,
                is_minimized=False,
                is_maximized=False,
                left=100,
                top=100,
                width=800,
                height=600,
                executable_path="C:\\Windows\\System32\\notepad.exe",
                create_time=1700000000.0,
            ),
            2002: WindowInfo(
                hwnd=2002,
                title="File Explorer",
                pid=1200,
                process_name="explorer.exe",
                is_visible=True,
                is_minimized=False,
                is_maximized=False,
                left=0,
                top=0,
                width=1280,
                height=720,
                executable_path="C:\\Windows\\explorer.exe",
                create_time=1700000001.0,
            ),
        }

    def discover_installed_apps(
        self,
        *,
        query: str | None,
        limit: int,
    ) -> tuple[tuple[InstalledAppInfo, ...], int]:
        items = list(self._apps)
        if query:
            needle = query.lower()
            items = [
                a for a in items if needle in a.app_name.lower() or needle in a.display_name.lower()
            ]
        return tuple(items[:limit]), len(items)

    def resolve_executable(self, app_name: str) -> InstalledAppInfo | None:
        norm = app_name.lower().removesuffix(".exe")
        for app in self._apps:
            if app.app_name.lower().removesuffix(".exe") == norm:
                return app
        return None

    def launch_application(
        self,
        executable_path: str,
        arguments: tuple[str, ...],
    ) -> int:
        self.launched.append((executable_path, arguments))
        return 5555

    def list_windows(
        self,
        *,
        app_name: str | None,
        title_contains: str | None,
        limit: int,
    ) -> tuple[WindowInfo, ...]:
        items = list(self._windows.values())
        if app_name:
            norm = app_name.lower().removesuffix(".exe")
            items = [w for w in items if w.process_name.lower().removesuffix(".exe") == norm]
        if title_contains:
            items = [w for w in items if title_contains.lower() in w.title.lower()]
        return tuple(items[:limit])

    def activate_window(self, hwnd: int) -> WindowInfo:
        self.activated_hwnds.append(hwnd)
        return self._windows[hwnd]

    def manage_window(
        self,
        hwnd: int,
        action: WindowAction,
        *,
        x: int | None,
        y: int | None,
        width: int | None,
        height: int | None,
    ) -> WindowInfo:
        win = self._windows[hwnd]
        if action == "minimize":
            updated = win.model_copy(update={"is_minimized": True, "is_maximized": False})
        elif action == "maximize":
            updated = win.model_copy(update={"is_minimized": False, "is_maximized": True})
        elif action == "restore":
            updated = win.model_copy(update={"is_minimized": False, "is_maximized": False})
        else:
            updated = win.model_copy(
                update={
                    "left": x or win.left,
                    "top": y or win.top,
                    "width": width or win.width,
                    "height": height or win.height,
                }
            )
        self._windows[hwnd] = updated
        return updated

    def close_application(
        self,
        app_name: str,
        *,
        force: bool,
        timeout_seconds: float,
        pid: int | None = None,
        create_time: float | None = None,
        expected_executable_path: str | None = None,
    ) -> tuple[int, ...]:
        self.closed_apps.append((app_name, force))
        return (4001,)

    def interact_ui_control(
        self,
        hwnd: int,
        *,
        control_name: str,
        action: UIControlAction,
        text: str | None,
    ) -> tuple[bool, str | None]:
        self.ui_actions.append((hwnd, control_name, action, text))
        if action == "read_text":
            return True, "Document text"
        return True, text


@pytest.mark.asyncio
async def test_discover_launch_window_and_close_enforce_allowlist_and_protected_processes() -> None:
    backend = _FakeWindowsAppBackend()
    allowed = frozenset({"notepad.exe"})
    registry = ToolRegistry()
    for tool in create_windows_app_tools(allowed_applications=allowed, backend=backend):
        registry.register(tool)

    executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(allowed_applications=allowed, allow_desktop_input=False)),
        require_audit_for_protected=False,
    )
    approver = _AlwaysApprove()

    # Read-only discovery and window listing auto-approve.
    discovered = await executor.execute(
        ToolInvocationRequest(
            tool_name="discover_installed_apps",
            arguments={"query": "notepad"},
        )
    )
    assert discovered.status is ToolExecutionStatus.SUCCEEDED
    assert discovered.output is not None
    assert discovered.output["returned_count"] == 1

    windows = await executor.execute(ToolInvocationRequest(tool_name="list_windows", arguments={}))
    assert windows.status is ToolExecutionStatus.SUCCEEDED
    assert windows.output is not None
    assert windows.output["returned_count"] == 2

    # Launch unlisted or protected app -> hard DENIED even with approver.
    denied_unlisted = await executor.execute(
        ToolInvocationRequest(
            tool_name="launch_application",
            arguments={"app_name": "code.exe"},
        ),
        approval_handler=approver,
    )
    assert denied_unlisted.status is ToolExecutionStatus.DENIED

    denied_protected = await executor.execute(
        ToolInvocationRequest(
            tool_name="close_application",
            arguments={"app_name": "explorer.exe"},
        ),
        approval_handler=approver,
    )
    assert denied_protected.status is ToolExecutionStatus.DENIED

    # Allowlisted app requires approval when no interactive approver is supplied.
    needs_approval = await executor.execute(
        ToolInvocationRequest(
            tool_name="launch_application",
            arguments={"app_name": "notepad.exe"},
        )
    )
    assert needs_approval.status is ToolExecutionStatus.APPROVAL_REQUIRED

    # Approved launch, activate, move/resize, and close succeed cleanly.
    launched = await executor.execute(
        ToolInvocationRequest(
            tool_name="launch_application",
            arguments={"app_name": "notepad.exe", "arguments": ["notes.txt"]},
        ),
        approval_handler=approver,
    )
    assert launched.status is ToolExecutionStatus.SUCCEEDED
    assert launched.output is not None
    assert launched.output["pid"] == 5555
    assert backend.launched == [("C:\\Windows\\System32\\notepad.exe", ("notes.txt",))]

    activated = await executor.execute(
        ToolInvocationRequest(
            tool_name="activate_window",
            arguments={"app_name": "notepad.exe", "title_contains": "Notepad"},
        ),
        approval_handler=approver,
    )
    assert activated.status is ToolExecutionStatus.SUCCEEDED
    assert backend.activated_hwnds == [1001]

    resized = await executor.execute(
        ToolInvocationRequest(
            tool_name="manage_window",
            arguments={
                "app_name": "notepad.exe",
                "action": "move_resize",
                "x": 50,
                "y": 60,
                "width": 900,
                "height": 700,
            },
        ),
        approval_handler=approver,
    )
    assert resized.status is ToolExecutionStatus.SUCCEEDED
    assert resized.output is not None
    assert resized.output["window"]["width"] == 900

    # Anti-spoofing: passing notepad.exe with File Explorer's hwnd MUST fail.
    spoof = await executor.execute(
        ToolInvocationRequest(
            tool_name="activate_window",
            arguments={"app_name": "notepad.exe", "hwnd": 2002},
        ),
        approval_handler=approver,
    )
    assert spoof.status is ToolExecutionStatus.FAILED

    closed = await executor.execute(
        ToolInvocationRequest(
            tool_name="close_application",
            arguments={"app_name": "notepad.exe"},
        ),
        approval_handler=approver,
    )
    assert closed.status is ToolExecutionStatus.SUCCEEDED
    assert closed.output is not None
    assert closed.output["closed_pids"] == [4001]


@pytest.mark.asyncio
async def test_interact_ui_control_requires_desktop_input_policy_and_approval() -> None:
    backend = _FakeWindowsAppBackend()
    allowed = frozenset({"notepad.exe"})
    registry = ToolRegistry()
    for tool in create_windows_app_tools(allowed_applications=allowed, backend=backend):
        registry.register(tool)

    approver = _AlwaysApprove()

    # Denied when allow_desktop_input=False.
    strict_executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(allowed_applications=allowed, allow_desktop_input=False)),
    )
    blocked = await strict_executor.execute(
        ToolInvocationRequest(
            tool_name="interact_ui_control",
            arguments={
                "app_name": "notepad.exe",
                "control_name": "Edit",
                "action": "set_text",
                "text": "Hello",
            },
        ),
        approval_handler=approver,
    )
    assert blocked.status is ToolExecutionStatus.DENIED

    # Permitted with explicit approval once allow_desktop_input=True.
    input_executor = ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(allowed_applications=allowed, allow_desktop_input=True)),
        require_audit_for_protected=False,
    )
    ok = await input_executor.execute(
        ToolInvocationRequest(
            tool_name="interact_ui_control",
            arguments={
                "app_name": "notepad.exe",
                "control_name": "Edit",
                "action": "set_text",
                "text": "Hello from AURA",
            },
        ),
        approval_handler=approver,
    )
    assert ok.status is ToolExecutionStatus.SUCCEEDED
    assert ok.output is not None
    assert ok.output["observed_text"] == "Hello from AURA"
    assert backend.ui_actions == [(1001, "Edit", "set_text", "Hello from AURA")]
