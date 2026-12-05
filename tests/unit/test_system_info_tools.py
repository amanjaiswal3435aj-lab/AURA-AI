"""Unit tests for PolicyEngine Windows boundaries and System Information tools."""

from pathlib import Path
from typing import Literal

import pytest

from aura.agent import (
    DEFAULT_PROTECTED_PROCESSES,
    PolicyConfig,
    PolicyDecisionKind,
    PolicyEngine,
    ToolExecutor,
)
from aura.tools import (
    DiskPartitionInfo,
    GetBatteryStatusOutput,
    GetDiskUsageOutput,
    GetNetworkStatusOutput,
    GetResourceUsageOutput,
    GetSystemInfoOutput,
    ListRunningProcessesOutput,
    NetworkInterfaceInfo,
    ProcessSummary,
    ToolCategory,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolMetadata,
    ToolRegistry,
    ToolRiskLevel,
    create_system_info_tools,
)


class _FakeSystemInfoBackend:
    """Deterministic telemetry backend covering edge cases without hardware flakiness."""

    def __init__(self, *, battery_present: bool = True) -> None:
        self._battery_present = battery_present

    def get_system_info(self) -> GetSystemInfoOutput:
        return GetSystemInfoOutput(
            os_name="Windows",
            os_release="11",
            os_version="10.0.22631",
            architecture="64bit",
            machine="AMD64",
            processor="Intel64 Family 6",
            hostname="AURA-WORKSTATION",
            python_version="3.14.10",
            cpu_physical_cores=8,
            cpu_logical_cores=16,
            total_memory_bytes=16 * 1024**3,
            boot_time_utc="2026-12-05T08:00:00+00:00",
            uptime_seconds=3600,
        )

    def get_resource_usage(self, sample_interval_seconds: float) -> GetResourceUsageOutput:
        return GetResourceUsageOutput(
            cpu_percent=24.5,
            cpu_per_core_percent=(20.0, 29.0),
            memory_total_bytes=16 * 1024**3,
            memory_available_bytes=10 * 1024**3,
            memory_used_bytes=6 * 1024**3,
            memory_percent=37.5,
            swap_total_bytes=4 * 1024**3,
            swap_used_bytes=256 * 1024**2,
            swap_percent=6.25,
        )

    def get_disk_usage(self, mount_point: str | None) -> GetDiskUsageOutput:
        disks = (
            DiskPartitionInfo(
                device="C:\\",
                mount_point="C:\\",
                filesystem_type="NTFS",
                total_bytes=512 * 1024**3,
                used_bytes=200 * 1024**3,
                free_bytes=312 * 1024**3,
                percent_used=39.06,
            ),
        )
        return GetDiskUsageOutput(disks=disks, disk_count=len(disks))

    def get_battery_status(self) -> GetBatteryStatusOutput:
        if not self._battery_present:
            return GetBatteryStatusOutput(
                present=False,
                note="No battery detected on this system.",
            )
        return GetBatteryStatusOutput(
            present=True,
            percent=82.0,
            power_plugged=True,
            seconds_left=None,
            note="Charging / AC power connected.",
        )

    def get_network_status(self, include_loopback: bool) -> GetNetworkStatusOutput:
        ifaces = (
            NetworkInterfaceInfo(
                name="Wi-Fi",
                is_up=True,
                speed_mbps=866,
                mtu=1500,
                ipv4_addresses=("192.168.1.42",),
                ipv6_addresses=(),
            ),
        )
        return GetNetworkStatusOutput(
            interfaces=ifaces,
            active_interface_count=1,
            bytes_sent=102400,
            bytes_recv=204800,
            packets_sent=120,
            packets_recv=240,
        )

    def list_running_processes(
        self,
        *,
        name_filter: str | None,
        sort_by: Literal["memory", "cpu", "name", "pid"],
        limit: int,
    ) -> ListRunningProcessesOutput:
        items = [
            ProcessSummary(
                pid=101,
                name="python.exe",
                status="running",
                cpu_percent=4.2,
                memory_rss_bytes=120 * 1024**2,
                memory_percent=0.75,
                num_threads=8,
            ),
            ProcessSummary(
                pid=202,
                name="notepad.exe",
                status="running",
                cpu_percent=0.1,
                memory_rss_bytes=18 * 1024**2,
                memory_percent=0.11,
                num_threads=2,
            ),
        ]
        if name_filter:
            items = [p for p in items if name_filter.lower() in p.name.lower()]
        trimmed = tuple(items[:limit])
        return ListRunningProcessesOutput(
            total_processes=len(items),
            returned_count=len(trimmed),
            processes=trimmed,
        )


def test_policy_engine_enforces_protected_processes_allowed_apps_and_desktop_input(
    tmp_path: Path,
) -> None:
    approved_dir = tmp_path / "screenshots"
    approved_dir.mkdir()

    launch_meta = ToolMetadata(
        name="launch_application",
        description="Launch an allowlisted Windows application.",
        category=ToolCategory.SYSTEM,
        risk_level=ToolRiskLevel.SYSTEM_ACTION,
        side_effects=True,
    )
    shortcut_meta = ToolMetadata(
        name="send_keyboard_shortcut",
        description="Send an authorized keyboard shortcut.",
        category=ToolCategory.SYSTEM,
        risk_level=ToolRiskLevel.SYSTEM_ACTION,
        side_effects=True,
    )
    screenshot_meta = ToolMetadata(
        name="capture_screenshot",
        description="Save a desktop screenshot into an approved folder.",
        category=ToolCategory.SYSTEM,
        risk_level=ToolRiskLevel.LOCAL_WRITE,
        side_effects=True,
    )

    assert "lsass.exe" in DEFAULT_PROTECTED_PROCESSES
    assert "explorer.exe" in DEFAULT_PROTECTED_PROCESSES

    engine = PolicyEngine(
        PolicyConfig(
            approved_directories=(approved_dir,),
            allowed_applications=frozenset({"notepad.exe", "code"}),
            allow_desktop_input=False,
        )
    )

    # Protected OS process is hard-denied even if passed without .exe or with full path.
    assert engine.is_process_protected("LSASS") is True
    assert engine.is_process_protected("C:\\Windows\\explorer.exe") is True
    assert (
        engine.evaluate(launch_meta, {"app_name": "explorer.exe"}).decision
        is PolicyDecisionKind.DENY
    )

    # Unlisted app is denied; allowlisted app requires explicit user approval.
    assert (
        engine.evaluate(launch_meta, {"app_name": "powershell.exe"}).decision
        is PolicyDecisionKind.DENY
    )
    assert (
        engine.evaluate(launch_meta, {"app_name": "notepad"}).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
    assert (
        engine.evaluate(launch_meta, {"app_name": "code.exe"}).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )

    # Desktop input is denied until explicitly enabled, then approval-gated.
    assert (
        engine.evaluate(shortcut_meta, {"keys": ["ctrl", "c"]}).decision
        is PolicyDecisionKind.DENY
    )
    enabled_input_engine = PolicyEngine(PolicyConfig(allow_desktop_input=True))
    assert (
        enabled_input_engine.evaluate(shortcut_meta, {"keys": ["ctrl", "c"]}).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )

    # System tools carrying file output paths are confined to approved_directories.
    assert (
        engine.evaluate(
            screenshot_meta,
            {"output_path": str(tmp_path / "outside.png")},
        ).decision
        is PolicyDecisionKind.DENY
    )
    assert (
        engine.evaluate(
            screenshot_meta,
            {"output_path": str(approved_dir / "shot.png")},
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )


@pytest.mark.asyncio
async def test_system_info_tools_execute_via_executor_with_fake_backend() -> None:
    registry = ToolRegistry()
    for tool in create_system_info_tools(_FakeSystemInfoBackend(battery_present=False)):
        registry.register(tool)

    executor = ToolExecutor(registry, PolicyEngine())

    sys_res = await executor.execute(
        ToolInvocationRequest(tool_name="get_system_info", arguments={})
    )
    assert sys_res.status is ToolExecutionStatus.SUCCEEDED
    assert sys_res.output is not None
    assert sys_res.output["os_name"] == "Windows"
    assert sys_res.output["cpu_logical_cores"] == 16

    usage_res = await executor.execute(
        ToolInvocationRequest(
            tool_name="get_resource_usage",
            arguments={"sample_interval_seconds": 0.0},
        )
    )
    assert usage_res.status is ToolExecutionStatus.SUCCEEDED
    assert usage_res.output is not None
    assert usage_res.output["cpu_percent"] == 24.5

    disk_res = await executor.execute(
        ToolInvocationRequest(tool_name="get_disk_usage", arguments={})
    )
    assert disk_res.status is ToolExecutionStatus.SUCCEEDED
    assert disk_res.output is not None
    assert disk_res.output["disk_count"] == 1

    bat_res = await executor.execute(
        ToolInvocationRequest(tool_name="get_battery_status", arguments={})
    )
    assert bat_res.status is ToolExecutionStatus.SUCCEEDED
    assert bat_res.output is not None
    assert bat_res.output["present"] is False

    net_res = await executor.execute(
        ToolInvocationRequest(tool_name="get_network_status", arguments={})
    )
    assert net_res.status is ToolExecutionStatus.SUCCEEDED
    assert net_res.output is not None
    assert net_res.output["active_interface_count"] == 1

    proc_res = await executor.execute(
        ToolInvocationRequest(
            tool_name="list_running_processes",
            arguments={"name_filter": "python", "limit": 5},
        )
    )
    assert proc_res.status is ToolExecutionStatus.SUCCEEDED
    assert proc_res.output is not None
    assert proc_res.output["returned_count"] == 1
    assert proc_res.output["processes"][0]["name"] == "python.exe"
    assert "cmdline" not in proc_res.output["processes"][0]


@pytest.mark.asyncio
async def test_real_psutil_system_info_tools_run_cleanly_on_local_host() -> None:
    registry = ToolRegistry()
    for tool in create_system_info_tools():
        registry.register(tool)

    executor = ToolExecutor(registry, PolicyEngine())

    sys_res = await executor.execute(
        ToolInvocationRequest(tool_name="get_system_info", arguments={})
    )
    assert sys_res.status is ToolExecutionStatus.SUCCEEDED
    assert sys_res.output is not None
    assert sys_res.output["cpu_logical_cores"] >= 1
    assert sys_res.output["total_memory_bytes"] > 0

    usage_res = await executor.execute(
        ToolInvocationRequest(
            tool_name="get_resource_usage",
            arguments={"sample_interval_seconds": 0.0},
        )
    )
    assert usage_res.status is ToolExecutionStatus.SUCCEEDED

    disk_res = await executor.execute(
        ToolInvocationRequest(tool_name="get_disk_usage", arguments={})
    )
    assert disk_res.status is ToolExecutionStatus.SUCCEEDED
    assert disk_res.output is not None
    assert disk_res.output["disk_count"] >= 1

    bat_res = await executor.execute(
        ToolInvocationRequest(tool_name="get_battery_status", arguments={})
    )
    assert bat_res.status is ToolExecutionStatus.SUCCEEDED

    net_res = await executor.execute(
        ToolInvocationRequest(tool_name="get_network_status", arguments={})
    )
    assert net_res.status is ToolExecutionStatus.SUCCEEDED

    proc_res = await executor.execute(
        ToolInvocationRequest(
            tool_name="list_running_processes",
            arguments={"limit": 5},
        )
    )
    assert proc_res.status is ToolExecutionStatus.SUCCEEDED
    assert proc_res.output is not None
    assert proc_res.output["returned_count"] >= 1
