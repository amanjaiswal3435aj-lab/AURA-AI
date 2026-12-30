"""Section 6 tests: telemetry, safe process control, Win32 timeout, clipboard, DPI, and UI."""

from __future__ import annotations

import ctypes
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil
import pytest

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools import (
    ActivateWindowInput,
    ActivateWindowTool,
    CloseApplicationInput,
    CloseApplicationReport,
    CloseApplicationTool,
    GetResourceUsageInput,
    GetResourceUsageTool,
    GetSystemInfoInput,
    GetSystemInfoTool,
    InteractUIControlInput,
    InteractUIControlTool,
    ListRunningProcessesInput,
    ListRunningProcessesTool,
    ListWindowsInput,
    ListWindowsTool,
    PerformMouseActionInput,
    PerformMouseActionTool,
    ProcessIdentityInfo,
    ReadClipboardTool,
    SendKeyboardShortcutInput,
    SendKeyboardShortcutTool,
    ToolExecutionError,
    WindowInfo,
)
from aura.tools.desktop_macros import (
    ForegroundWindowSnapshot,
    TypeIntoFocusedFieldInput,
    TypeIntoFocusedFieldTool,
)
from aura.tools.desktop_ops import Win32DesktopBackend
from aura.tools.os_controls import (
    GetSystemVolumeInput,
    GetSystemVolumeTool,
    VolumeSnapshot,
    WindowsOSControlBackend,
)
from aura.tools.self_healing import (
    CheckSystemThermalsAndWorkloadInput,
    CheckSystemThermalsAndWorkloadTool,
    ThermalSample,
)
from aura.tools.system_info import PsutilSystemInfoBackend
from aura.tools.windows_apps import (
    InspectWindowUIInput,
    InspectWindowUITool,
    Win32ApplicationBackend,
)


# ---------------------------------------------------------------------------
# 6.1 System telemetry tools
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s6_1_system_telemetry_payloads_and_com_mta_resilience() -> None:
    backend = PsutilSystemInfoBackend()

    sys_info = await GetSystemInfoTool(backend=backend).execute(GetSystemInfoInput())
    assert sys_info.os_name
    assert sys_info.cpu_logical_cores >= 1
    assert sys_info.total_memory_bytes > 0

    usage = await GetResourceUsageTool(backend=backend).execute(
        GetResourceUsageInput(sample_interval_seconds=0.0)
    )
    assert 0.0 <= usage.cpu_percent <= 100.0
    assert all(0.0 <= core <= 100.0 for core in usage.cpu_per_core_percent)
    assert 0.0 <= usage.memory_percent <= 100.0

    procs = await ListRunningProcessesTool(backend=backend).execute(
        ListRunningProcessesInput(limit=5, sort_by="memory")
    )
    assert procs.returned_count <= 5
    assert procs.total_processes >= procs.returned_count

    class _FakeThermalBackend:
        def read_thermals(self) -> tuple[ThermalSample, ...]:
            return (
                ThermalSample(sensor_name="acpi_thermal", temperature_c=52.5),
                ThermalSample(sensor_name="acpi_thermal", temperature_c=61.0),
            )

    class _ZombieProc:
        @property
        def info(self) -> dict[str, object]:
            raise psutil.ZombieProcess(pid=9999)

    class _ValidProc:
        info = {"pid": 4242, "name": "python.exe", "memory_info": SimpleNamespace(rss=50 * 1024**2)}

    with (
        patch("aura.tools.self_healing.psutil.cpu_percent", return_value=104.2),
        patch(
            "aura.tools.self_healing.psutil.process_iter",
            return_value=[_ZombieProc(), _ValidProc()],
        ),
    ):
        therm = await CheckSystemThermalsAndWorkloadTool(_FakeThermalBackend()).execute(
            CheckSystemThermalsAndWorkloadInput(cpu_warn_percent=90.0, top_processes=3)
        )
    assert therm.cpu_percent == 100.0
    assert therm.sensors == {"acpi_thermal": 52.5, "acpi_thermal_2": 61.0}
    assert therm.thermal_high_c == 61.0
    assert therm.thermal_or_load_warning is True
    assert len(therm.top_memory_processes) == 1
    assert therm.top_memory_processes[0].pid == 4242

    # Volume tool returns clean payload via backend
    fake_os = SimpleNamespace(get_volume=lambda: VolumeSnapshot(volume_percent=48, muted=False))
    vol = await GetSystemVolumeTool(backend=fake_os).execute(GetSystemVolumeInput())
    assert vol.volume_percent == 48
    assert vol.muted is False

    # COM CoInitialize OSError (e.g. RPC_E_CHANGED_MODE on MTA thread) must NOT crash or unbalance
    uninit_calls: list[bool] = []
    fake_endpoint = SimpleNamespace(
        GetMasterVolumeLevelScalar=lambda: 0.65,
        GetMute=lambda: 0,
    )
    fake_iface = SimpleNamespace(QueryInterface=lambda _iid: fake_endpoint)
    fake_device = SimpleNamespace(Activate=lambda *_a: fake_iface)
    fake_enum = SimpleNamespace(GetDefaultAudioEndpoint=lambda *_a: fake_device)

    class _FakeGUID(ctypes.Structure):
        _fields_ = [("data", ctypes.c_int)]

        def __init__(self, _value: str = "") -> None:
            super().__init__(0)

    class _FakeIUnknown(ctypes.Structure):
        pass

    fake_comtypes = SimpleNamespace(
        CLSCTX_ALL=1,
        COMMETHOD=lambda *a, **k: None,
        GUID=_FakeGUID,
        IUnknown=_FakeIUnknown,
        CoInitialize=MagicMock(side_effect=OSError("RPC_E_CHANGED_MODE")),
        CoUninitialize=lambda: uninit_calls.append(True),
        CoCreateInstance=lambda *_a, **_k: fake_enum,
    )
    with patch.dict(sys.modules, {"comtypes": fake_comtypes}):
        snap = WindowsOSControlBackend().get_volume()
    assert snap.volume_percent == 65
    assert snap.muted is False
    assert uninit_calls == []


# ---------------------------------------------------------------------------
# 6.2 Safe window & process control
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s6_2_close_application_graceful_vs_force_identity_binding() -> None:
    ident = ProcessIdentityInfo(
        pid=4321,
        process_name="notepad.exe",
        executable_path=r"C:\Windows\System32\notepad.exe",
        create_time=1700000000.0,
    )

    class _FakeCloseBackend:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def resolve_executable(self, app_name: str):
            return SimpleNamespace(executable_path=r"C:\Windows\System32\notepad.exe")

        def close_application(self, app_name: str, **kwargs) -> CloseApplicationReport:
            self.calls.append({"app_name": app_name, **kwargs})
            return CloseApplicationReport(closed_processes=(ident,))

    fake = _FakeCloseBackend()
    tool = CloseApplicationTool(allowed_applications=("notepad",), backend=fake)

    # Tool-layer enforcement: force=True without create_time or pid must fail closed.
    with pytest.raises(ToolExecutionError, match="pid and create_time"):
        await tool.execute(CloseApplicationInput(app_name="notepad", force=True, pid=4321))
    with pytest.raises(ToolExecutionError, match="pid and create_time"):
        await tool.execute(
            CloseApplicationInput(app_name="notepad", force=True, create_time=1700000000.0)
        )

    # Graceful close (force=False) succeeds without pid/create_time.
    graceful = await tool.execute(CloseApplicationInput(app_name="notepad", force=False))
    assert graceful.forced is False
    assert graceful.closed_pids == (4321,)
    assert fake.calls[-1]["force"] is False

    # Backend-level test: force=False posts WM_CLOSE ONLY and NEVER calls terminate/kill.
    posted_msgs: list[tuple[int, int]] = []
    fake_proc = MagicMock()
    fake_proc.pid = 4321
    fake_user32 = SimpleNamespace(
        PostMessageW=lambda hwnd, msg, _wp, _lp: posted_msgs.append((int(hwnd), int(msg))) or 1
    )
    win_backend = Win32ApplicationBackend()
    with (
        patch.object(win_backend, "_ensure_windows", return_value=None),
        patch("aura.tools.windows_apps._get_win32_user32", return_value=fake_user32),
        patch("aura.tools.windows_apps.psutil.Process", return_value=fake_proc),
        patch.object(win_backend, "_inspect_process_identity", return_value=ident),
        patch.object(win_backend, "_verify_live_identity", return_value=fake_proc),
        patch.object(win_backend, "_list_top_level_hwnds_for_pids", return_value=[(9001, 4321)]),
        patch("aura.tools.windows_apps.psutil.wait_procs", return_value=([], [fake_proc])),
    ):
        rep = win_backend.close_application(
            "notepad",
            force=False,
            timeout_seconds=0.1,
            pid=4321,
            create_time=1700000000.0,
            expected_executable_path=r"C:\Windows\System32\notepad.exe",
        )
    assert posted_msgs == [(9001, 0x0010)]
    assert rep.remaining_processes == (ident,)
    fake_proc.terminate.assert_not_called()
    fake_proc.kill.assert_not_called()

    # Backend-level test: force=True rejects canonical executable mismatch and PID reuse.
    with (
        patch.object(win_backend, "_ensure_windows", return_value=None),
        patch("aura.tools.windows_apps._get_win32_user32", return_value=fake_user32),
        patch("aura.tools.windows_apps.psutil.Process", return_value=fake_proc),
        patch.object(win_backend, "_inspect_process_identity", return_value=ident),
    ):
        with pytest.raises(ToolExecutionError, match="canonical executable path"):
            win_backend.close_application(
                "notepad",
                force=True,
                timeout_seconds=0.2,
                pid=4321,
                create_time=1700000000.0,
                expected_executable_path=r"C:\Evil\notepad.exe",
            )
        with pytest.raises(ToolExecutionError, match="creation time mismatch"):
            win_backend.close_application(
                "notepad",
                force=True,
                timeout_seconds=0.2,
                pid=4321,
                create_time=1600000000.0,
                expected_executable_path=r"C:\Windows\System32\notepad.exe",
            )


# ---------------------------------------------------------------------------
# 6.3 Non-blocking Win32 messaging
# ---------------------------------------------------------------------------
def test_s6_3_send_message_timeout_prevents_hang_and_no_raw_sendmessagew() -> None:
    # Static check: zero blocking SendMessageW/SendMessageA call sites in src/aura/tools/
    tools_root = Path("src/aura/tools")
    rx = re.compile(r"\bSendMessage[WA]?\s*\(")
    for py_file in sorted(tools_root.rglob("*.py")):
        content = py_file.read_text(encoding="utf-8", errors="replace")
        assert not rx.search(content), f"Found blocking SendMessage call in {py_file}"

    # Runtime check: SendMessageTimeoutW returns 0 -> raises ToolExecutionError with timeout info.
    captured_flags: list[int] = []

    def _timeout_call(_hwnd, _msg, _wp, _lp, flags, _timeout_ms, _out_ptr):
        captured_flags.append(int(flags))
        return 0

    fake_user32 = SimpleNamespace(SendMessageTimeoutW=_timeout_call)
    with pytest.raises(ToolExecutionError, match="SendMessageTimeoutW timed out"):
        Win32ApplicationBackend._send_message_bounded(
            fake_user32, 1234, 0x000C, 0, 0, timeout_ms=250
        )
    assert captured_flags == [0x0001 | 0x0002]


# ---------------------------------------------------------------------------
# 6.4 Clipboard safety
# ---------------------------------------------------------------------------
def test_s6_4_clipboard_policy_default_deny_per_op_approval_and_memory_ordering() -> None:
    read_meta = ReadClipboardTool().metadata

    # Default policy denies read_clipboard.
    deny_engine = PolicyEngine(PolicyConfig())
    d_default = deny_engine.evaluate(read_meta, {})
    assert d_default.decision is PolicyDecisionKind.DENY

    # Even when allow_clipboard_read=True, per-operation approval is still required.
    allow_engine = PolicyEngine(PolicyConfig(allow_clipboard_read=True))
    d_enabled = allow_engine.evaluate(read_meta, {})
    assert d_enabled.decision is PolicyDecisionKind.REQUIRE_APPROVAL

    # write_clipboard allocates & fills GlobalAlloc memory BEFORE OpenClipboard/EmptyClipboard.
    events: list[str] = []
    buf = ctypes.create_string_buffer(64)
    buf_addr = ctypes.addressof(buf)

    class _FakeKernel32:
        def GlobalAlloc(self, _flags: int, _size: int) -> int:
            events.append("GlobalAlloc")
            return 0xBEEF

        def GlobalLock(self, _h: int) -> int:
            events.append("GlobalLock")
            return buf_addr

        def GlobalUnlock(self, _h: int) -> int:
            events.append("GlobalUnlock")
            return 1

        def GlobalFree(self, _h: int) -> int:
            events.append("GlobalFree")
            return 0

    class _FakeUser32:
        def __init__(self, *, fail_set: bool = False) -> None:
            self._fail_set = fail_set

        def OpenClipboard(self, _hwnd) -> int:
            events.append("OpenClipboard")
            return 1

        def EmptyClipboard(self) -> int:
            events.append("EmptyClipboard")
            return 1

        def SetClipboardData(self, _fmt: int, _h: int) -> int:
            events.append("SetClipboardData")
            return 0 if self._fail_set else 0xBEEF

        def CloseClipboard(self) -> int:
            events.append("CloseClipboard")
            return 1

    wb = Win32DesktopBackend()
    with patch.object(
        wb, "_apis", return_value=(_FakeUser32(fail_set=False), _FakeKernel32(), None)
    ):
        wb.write_clipboard("safe")
    assert events.index("GlobalAlloc") < events.index("EmptyClipboard")
    assert events.index("GlobalUnlock") < events.index("EmptyClipboard")
    assert "GlobalFree" not in events

    # If SetClipboardData fails, GlobalFree MUST release hglobal.
    events.clear()
    with patch.object(
        wb, "_apis", return_value=(_FakeUser32(fail_set=True), _FakeKernel32(), None)
    ):
        with pytest.raises(ToolExecutionError, match="Failed to set clipboard text"):
            wb.write_clipboard("safe")
    assert "GlobalFree" in events


# ---------------------------------------------------------------------------
# 6.5 Screenshots & DPI
# ---------------------------------------------------------------------------
def test_s6_5_screenshot_top_down_dib_multimonitor_bounds_and_gdi_cleanup() -> None:
    recorded_bi_heights: list[int] = []
    cleanup_ops: list[str] = []
    pixel_buf = ctypes.create_string_buffer(b"\x10\x20\x30\xff" * 4)

    class _FakeUser32:
        def GetSystemMetrics(self, idx: int) -> int:
            return {76: -1920, 77: -1080, 78: 3840, 79: 2160}.get(idx, 1920)

        def GetDC(self, _hwnd) -> int:
            return 101

        def ReleaseDC(self, _hwnd, hdc: int) -> int:
            cleanup_ops.append(f"ReleaseDC:{hdc}")
            return 1

    class _FakeGdi32:
        def __init__(self, *, bitblt_ok: bool = True) -> None:
            self._bitblt_ok = bitblt_ok

        def CreateCompatibleDC(self, _hdc: int) -> int:
            return 202

        def CreateDIBSection(self, _hdc, bmi_ptr, _usage, bits_ptr_ref, _sec, _off) -> int:
            bmi_obj = bmi_ptr._obj
            recorded_bi_heights.append(int(bmi_obj.bmiHeader.biHeight))
            bits_ptr_ref._obj.value = ctypes.addressof(pixel_buf)
            return 303

        def SelectObject(self, _hdc: int, obj: int) -> int:
            if obj == 999:
                cleanup_ops.append("DeselectHbmp")
            return 999

        def BitBlt(self, *_args) -> int:
            return 1 if self._bitblt_ok else 0

        def GdiFlush(self) -> int:
            return 1

        def DeleteObject(self, obj: int) -> int:
            cleanup_ops.append(f"DeleteObject:{obj}")
            return 1

        def DeleteDC(self, hdc: int) -> int:
            cleanup_ops.append(f"DeleteDC:{hdc}")
            return 1

    wb = Win32DesktopBackend()
    # 1. Negative left/top region on left/upper monitor succeeds with top-down DIB (biHeight == -2).
    with patch.object(wb, "_apis", return_value=(_FakeUser32(), None, _FakeGdi32(bitblt_ok=True))):
        png, w, h = wb.capture_screenshot(region=(-1920, -1080, 2, 2))
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert (w, h) == (2, 2)
    assert recorded_bi_heights == [-2]
    assert cleanup_ops == ["DeselectHbmp", "DeleteObject:303", "DeleteDC:202", "ReleaseDC:101"]

    # 2. Region outside virtual screen bounds is rejected.
    with patch.object(wb, "_apis", return_value=(_FakeUser32(), None, _FakeGdi32(bitblt_ok=True))):
        with pytest.raises(ToolExecutionError, match="exceeds virtual display bounds"):
            wb.capture_screenshot(region=(-2000, 0, 10, 10))

    # 3. BitBlt failure still cleans up all GDI handles cleanly.
    cleanup_ops.clear()
    with patch.object(wb, "_apis", return_value=(_FakeUser32(), None, _FakeGdi32(bitblt_ok=False))):
        with pytest.raises(ToolExecutionError, match="BitBlt capture failed"):
            wb.capture_screenshot(region=(0, 0, 2, 2))
    assert cleanup_ops == ["DeselectHbmp", "DeleteObject:303", "DeleteDC:202", "ReleaseDC:101"]


# ---------------------------------------------------------------------------
# 6.6 UI automation controls
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_s6_6_all_seven_ui_automation_controls() -> None:
    win = WindowInfo(
        hwnd=5050,
        pid=2222,
        process_name="notepad.exe",
        executable_path=r"C:\Windows\System32\notepad.exe",
        create_time=1700000000.0,
        title="Untitled - Notepad",
        is_visible=True,
        is_minimized=False,
        is_maximized=False,
        left=0,
        top=0,
        width=800,
        height=600,
    )

    class _FakeWinBackend:
        def resolve_executable(self, _app: str):
            return SimpleNamespace(executable_path=r"C:\Windows\System32\notepad.exe")

        def list_windows(self, **_kwargs):
            return (win,)

        def activate_window(self, _hwnd: int) -> WindowInfo:
            return win

        def inspect_window_ui(self, _hwnd: int, *, max_controls: int = 40):
            return (
                "uia",
                [
                    {
                        "index": 1,
                        "name": "Text Editor",
                        "control_type": "Edit",
                        "automation_id": "15",
                        "enabled": True,
                        "offscreen": False,
                        "rect": (10, 40, 790, 580),
                        "value_preview": "",
                    }
                ],
                1,
            )

        def interact_ui_control(self, _hwnd: int, **kwargs):
            return True, kwargs.get("text")

    win_backend = _FakeWinBackend()

    # 1. list_windows
    listed = await ListWindowsTool(backend=win_backend).execute(
        ListWindowsInput(app_name="notepad")
    )
    assert listed.returned_count == 1

    # 2. activate_window
    activated = await ActivateWindowTool(
        allowed_applications=("notepad",), backend=win_backend
    ).execute(ActivateWindowInput(app_name="notepad"))
    assert activated.activated is True

    # 3. inspect_window_ui
    inspected = await InspectWindowUITool(backend=win_backend).execute(
        InspectWindowUIInput(app_name="notepad")
    )
    assert inspected.total_found == 1
    assert inspected.backend_mode == "uia"
    assert inspected.controls[0].name == "Text Editor"

    # 4. interact_ui_control
    interacted = await InteractUIControlTool(
        allowed_applications=("notepad",), backend=win_backend
    ).execute(
        InteractUIControlInput(
            app_name="notepad", control_name="Text Editor", action="set_text", text="hello"
        )
    )
    assert interacted.succeeded is True
    assert interacted.observed_text == "hello"

    # 5. type_into_focused_field (blocks protected foreground process, succeeds on Notepad)
    class _FakeMacroBackend:
        def __init__(self, fg: ForegroundWindowSnapshot) -> None:
            self.fg = fg

        def get_foreground_window(self) -> ForegroundWindowSnapshot:
            return self.fg

        def type_unicode_text(self, text: str, *, press_enter: bool = False) -> int:
            return len(text)

    prot_tool = TypeIntoFocusedFieldTool(
        _FakeMacroBackend(ForegroundWindowSnapshot(hwnd=1, process_name="lsass.exe", title="")),
        protected_processes=("lsass.exe",),
    )
    with pytest.raises(ToolExecutionError, match="protected foreground process"):
        await prot_tool.execute(TypeIntoFocusedFieldInput(text="secret"))

    ok_type_tool = TypeIntoFocusedFieldTool(
        _FakeMacroBackend(
            ForegroundWindowSnapshot(
                hwnd=5050, process_name="notepad.exe", title="Untitled - Notepad"
            )
        ),
        protected_processes=("lsass.exe",),
    )
    typed = await ok_type_tool.execute(
        TypeIntoFocusedFieldInput(text="hello world", expected_app="notepad.exe")
    )
    assert typed.characters_typed == 11

    # 6. send_keyboard_shortcut (blocks Ctrl+Alt+Del, allows Ctrl+S)
    fake_desktop = SimpleNamespace(
        send_keyboard_shortcut=MagicMock(),
        get_virtual_screen_bounds=lambda: (-1920, 0, 3840, 1080),
        get_screen_size=lambda: (3840, 1080),
        perform_mouse_action=MagicMock(),
    )
    kb_tool = SendKeyboardShortcutTool(backend=fake_desktop)
    with pytest.raises(ToolExecutionError, match="blocked for safety"):
        await kb_tool.execute(SendKeyboardShortcutInput(keys=("ctrl", "alt", "delete")))
    kb_res = await kb_tool.execute(SendKeyboardShortcutInput(keys=("ctrl", "s")))
    assert kb_res.sent is True

    # 7. perform_mouse_action (validates multi-monitor bounds and non-zero scroll_delta)
    mouse_tool = PerformMouseActionTool(backend=fake_desktop)
    m_res = await mouse_tool.execute(PerformMouseActionInput(action="click", x=-500, y=200))
    assert m_res.performed is True
    with pytest.raises(ToolExecutionError, match="outside virtual screen bounds"):
        await mouse_tool.execute(PerformMouseActionInput(action="click", x=-2500, y=200))
    with pytest.raises(ToolExecutionError, match="non-zero scroll_delta"):
        await mouse_tool.execute(
            PerformMouseActionInput(action="scroll", x=100, y=100, scroll_delta=0)
        )
