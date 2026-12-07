"""Security & native Windows tests for S2.1-S2.3 application and process safety."""

import subprocess
import sys
from pathlib import Path

import psutil
import pytest

from aura.agent import (
    ApprovalDecision,
    ApprovalRequest,
    PolicyConfig,
    PolicyDecisionKind,
    PolicyEngine,
    ToolExecutor,
)
from aura.tools import (
    ActivateWindowInput,
    ActivateWindowTool,
    CloseApplicationInput,
    CloseApplicationReport,
    CloseApplicationTool,
    InstalledAppInfo,
    ToolExecutionError,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolRegistry,
    Win32ApplicationBackend,
    WindowInfo,
    create_windows_app_tools,
)
from aura.tools.windows_apps import _get_win32_user32


class _AlwaysApprove:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="security_test",
        )


class _UnverifiableWindowBackend:
    """Backend returning unverifiable and spoofed-path windows for identity tests."""

    def discover_installed_apps(self, *, query, limit):
        return (), 0

    def resolve_executable(self, app_name: str) -> InstalledAppInfo | None:
        if app_name.lower().removesuffix(".exe") == "notepad":
            return InstalledAppInfo(
                app_name="notepad.exe",
                display_name="Notepad",
                executable_path=r"C:\Windows\System32\notepad.exe",
                source="trusted_system_dir",
            )
        return None

    def launch_application(self, executable_path: str, arguments: tuple[str, ...]) -> int:
        return 9999

    def list_windows(self, *, app_name, title_contains, limit):
        return (
            WindowInfo(
                hwnd=3001,
                title="Unverifiable Notepad",
                pid=7001,
                process_name="notepad.exe",
                is_visible=True,
                is_minimized=False,
                is_maximized=False,
                left=0,
                top=0,
                width=400,
                height=300,
                executable_path=None,
                create_time=None,
            ),
            WindowInfo(
                hwnd=3002,
                title="Spoofed Temp Notepad",
                pid=7002,
                process_name="notepad.exe",
                is_visible=True,
                is_minimized=False,
                is_maximized=False,
                left=0,
                top=0,
                width=400,
                height=300,
                executable_path=r"C:\Temp\evil\notepad.exe",
                create_time=1700000100.0,
            ),
        )

    def activate_window(self, hwnd: int) -> WindowInfo:
        raise AssertionError("activate_window must never be called on unverifiable/spoofed targets")

    def manage_window(self, hwnd: int, action, **kwargs) -> WindowInfo:
        raise AssertionError("manage_window must never be called")

    def close_application(self, app_name: str, **kwargs) -> CloseApplicationReport:
        return CloseApplicationReport()

    def interact_ui_control(self, hwnd: int, **kwargs):
        raise AssertionError("interact_ui_control must never be called")


@pytest.mark.asyncio
async def test_rejects_unverifiable_and_spoofed_path_window_targets() -> None:
    backend = _UnverifiableWindowBackend()
    tool = ActivateWindowTool(allowed_applications={"notepad.exe"}, backend=backend)

    # Unverifiable executable/create_time must be rejected.
    with pytest.raises(ToolExecutionError, match="could not be verified"):
        await tool.execute(ActivateWindowInput(app_name="notepad.exe", hwnd=3001))

    # Basename match from untrusted temp path must be rejected against canonical System32 path.
    with pytest.raises(ToolExecutionError, match="canonical executable path"):
        await tool.execute(ActivateWindowInput(app_name="notepad.exe", hwnd=3002))


@pytest.mark.asyncio
async def test_policy_and_tool_require_verified_pid_for_force_close() -> None:
    allowed = frozenset({"notepad.exe"})
    engine = PolicyEngine(PolicyConfig(allowed_applications=allowed))
    close_tool = CloseApplicationTool(
        allowed_applications=allowed,
        backend=_UnverifiableWindowBackend(),
    )

    # PolicyEngine denies force=True without an explicit target pid.
    denied = engine.evaluate(
        close_tool.metadata,
        {"app_name": "notepad.exe", "force": True},
    )
    assert denied.decision is PolicyDecisionKind.DENY

    # PolicyEngine denies force=True when create_time snapshot is missing.
    denied_no_ct = engine.evaluate(
        close_tool.metadata,
        {"app_name": "notepad.exe", "force": True, "pid": 4001},
    )
    assert denied_no_ct.decision is PolicyDecisionKind.DENY

    # PolicyEngine requires explicit approval when force=True has pid and create_time.
    requires = engine.evaluate(
        close_tool.metadata,
        {"app_name": "notepad.exe", "force": True, "pid": 4001, "create_time": 1700000000.0},
    )
    assert requires.decision is PolicyDecisionKind.REQUIRE_APPROVAL

    # Defense-in-depth inside CloseApplicationTool also refuses force=True without pid.
    with pytest.raises(ToolExecutionError, match="explicit verified target pid"):
        await close_tool.execute(CloseApplicationInput(app_name="notepad.exe", force=True))


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows process and ctypes tests")
def test_win32_user32_signatures_and_path_spoofing_protection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. All critical user32 signatures have explicit argtypes & restype.
    user32 = _get_win32_user32()
    for fn_name in (
        "IsWindow",
        "IsWindowVisible",
        "IsIconic",
        "IsZoomed",
        "GetWindowTextLengthW",
        "GetWindowTextW",
        "GetClassNameW",
        "GetWindowThreadProcessId",
        "GetWindowRect",
        "EnumWindows",
        "EnumChildWindows",
        "ShowWindow",
        "SetForegroundWindow",
        "MoveWindow",
        "PostMessageW",
        "SendMessageW",
        "SetFocus",
    ):
        fn = getattr(user32, fn_name)
        assert fn.argtypes is not None, f"{fn_name} missing argtypes"
        assert fn.restype is not None, f"{fn_name} missing restype"

    # 2. Drop a fake executable into a PATH-prepended temp folder; backend must ignore PATH spoof.
    spoof_dir = tmp_path / "spoof_path"
    spoof_dir.mkdir()
    fake_exe = spoof_dir / "definitely_spoofed_aura_test_app.exe"
    fake_exe.write_bytes(b"MZ_FAKE")
    monkeypatch.setenv("PATH", f"{spoof_dir};{tmp_path}")

    backend = Win32ApplicationBackend()
    assert backend.resolve_executable("definitely_spoofed_aura_test_app.exe") is None

    # 3. Relative path launch attempt rejected to prevent CWD spoofing.
    with pytest.raises(ToolExecutionError, match="Relative executable path"):
        backend.resolve_executable(r".\spoof_path\definitely_spoofed_aura_test_app.exe")


@pytest.mark.skipif(sys.platform != "win32", reason="Real Windows 11 harmless child process test")
@pytest.mark.asyncio
async def test_real_windows_graceful_close_never_terminates_and_force_close_verifies_identity() -> (
    None
):
    """Spawn a harmless isolated python child process to verify graceful vs. forced close."""
    canonical_python = str(Path(sys.executable).resolve())
    child = subprocess.Popen(
        [canonical_python, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        proc = psutil.Process(child.pid)
        ctime = proc.create_time()
        backend = Win32ApplicationBackend()

        # 1. Graceful close (force=False) on a windowless child MUST NOT terminate/kill it.
        graceful_report = backend.close_application(
            canonical_python,
            force=False,
            timeout_seconds=0.3,
            pid=child.pid,
            create_time=ctime,
            expected_executable_path=canonical_python,
        )
        assert child.poll() is None, "force=False must NEVER call terminate() or kill()"
        assert [p.pid for p in graceful_report.closed_processes] == []
        assert [p.pid for p in graceful_report.remaining_processes] == [child.pid]

        # 2. Wrong create_time (simulating PID reuse) MUST be rejected without terminating child.
        with pytest.raises(ToolExecutionError, match="creation time mismatch"):
            backend.close_application(
                canonical_python,
                force=True,
                timeout_seconds=1.0,
                pid=child.pid,
                create_time=ctime - 120.0,
                expected_executable_path=canonical_python,
            )
        assert child.poll() is None

        # 3. Wrong canonical executable path MUST be rejected without terminating child.
        with pytest.raises(ToolExecutionError, match="canonical executable path"):
            backend.close_application(
                canonical_python,
                force=True,
                timeout_seconds=1.0,
                pid=child.pid,
                create_time=ctime,
                expected_executable_path=r"C:\Windows\System32\notepad.exe",
            )
        assert child.poll() is None

        # 4. Authorized force=True via ToolExecutor with exact canonical path + pid + create_time
        # terminates ONLY the verified harmless child and reports its exact identity.
        registry = ToolRegistry()
        for tool in create_windows_app_tools(
            allowed_applications={canonical_python},
            backend=backend,
        ):
            registry.register(tool)

        executor = ToolExecutor(
            registry,
            PolicyEngine(PolicyConfig(allowed_applications=frozenset({canonical_python}))),
            require_audit_for_protected=False,
        )
        res = await executor.execute(
            ToolInvocationRequest(
                tool_name="close_application",
                arguments={
                    "app_name": canonical_python,
                    "force": True,
                    "timeout_seconds": 3.0,
                    "pid": child.pid,
                    "create_time": ctime,
                },
            ),
            approval_handler=_AlwaysApprove(),
        )
        assert res.status is ToolExecutionStatus.SUCCEEDED
        assert res.output is not None
        assert res.output["closed_pids"] == [child.pid]
        assert res.output["remaining_pids"] == []
        assert len(res.output["closed_processes"]) == 1
        assert res.output["closed_processes"][0]["pid"] == child.pid
        assert child.wait(timeout=3.0) is not None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=3.0)
