"""Read-only Windows system telemetry tools backed by psutil and platform."""

import asyncio
import platform
import socket
import time
from datetime import UTC, datetime
from typing import Literal, Protocol, runtime_checkable

import psutil
from pydantic import Field

from aura.tools.base import BaseTool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError


class GetSystemInfoInput(StrictToolModel):
    """Input model for get_system_info (no arguments required)."""


class GetSystemInfoOutput(StrictToolModel):
    """Basic OS, hardware, and uptime details for the local machine."""

    os_name: str
    os_release: str
    os_version: str
    architecture: str
    machine: str
    processor: str
    hostname: str
    python_version: str
    cpu_physical_cores: int | None = None
    cpu_logical_cores: int = Field(ge=1)
    total_memory_bytes: int = Field(ge=0)
    boot_time_utc: str
    uptime_seconds: int = Field(ge=0)


class GetResourceUsageInput(StrictToolModel):
    """Input model for live CPU, RAM, and swap utilization."""

    sample_interval_seconds: float = Field(default=0.1, ge=0.0, le=1.0)


class GetResourceUsageOutput(StrictToolModel):
    """Snapshot of CPU, virtual memory, and swap usage."""

    cpu_percent: float = Field(ge=0.0, le=100.0)
    cpu_per_core_percent: tuple[float, ...] = ()
    memory_total_bytes: int = Field(ge=0)
    memory_available_bytes: int = Field(ge=0)
    memory_used_bytes: int = Field(ge=0)
    memory_percent: float = Field(ge=0.0, le=100.0)
    swap_total_bytes: int = Field(ge=0)
    swap_used_bytes: int = Field(ge=0)
    swap_percent: float = Field(ge=0.0, le=100.0)


class DiskPartitionInfo(StrictToolModel):
    """Storage metrics for one mounted partition or drive."""

    device: str
    mount_point: str
    filesystem_type: str
    total_bytes: int = Field(ge=0)
    used_bytes: int = Field(ge=0)
    free_bytes: int = Field(ge=0)
    percent_used: float = Field(ge=0.0, le=100.0)


class GetDiskUsageInput(StrictToolModel):
    """Optional filter for one specific drive or mount point (e.g., 'C:\\')."""

    mount_point: str | None = Field(default=None, max_length=260)


class GetDiskUsageOutput(StrictToolModel):
    """Disk and storage information across local drives."""

    disks: tuple[DiskPartitionInfo, ...]
    disk_count: int = Field(ge=0)


class GetBatteryStatusInput(StrictToolModel):
    """Input model for get_battery_status (no arguments required)."""


class GetBatteryStatusOutput(StrictToolModel):
    """Battery charge and AC power state where supported by hardware."""

    present: bool
    percent: float | None = Field(default=None, ge=0.0, le=100.0)
    power_plugged: bool | None = None
    seconds_left: int | None = Field(default=None, ge=0)
    note: str | None = None


class NetworkInterfaceInfo(StrictToolModel):
    """Local network adapter status and IP addresses."""

    name: str
    is_up: bool
    speed_mbps: int = Field(ge=0)
    mtu: int = Field(ge=0)
    ipv4_addresses: tuple[str, ...] = ()
    ipv6_addresses: tuple[str, ...] = ()


class GetNetworkStatusInput(StrictToolModel):
    """Input model for querying local network interfaces and I/O counters."""

    include_loopback: bool = False


class GetNetworkStatusOutput(StrictToolModel):
    """Local network adapter states and cumulative I/O counters."""

    interfaces: tuple[NetworkInterfaceInfo, ...]
    active_interface_count: int = Field(ge=0)
    bytes_sent: int = Field(ge=0)
    bytes_recv: int = Field(ge=0)
    packets_sent: int = Field(ge=0)
    packets_recv: int = Field(ge=0)


class ProcessSummary(StrictToolModel):
    """Privacy-safe running process entry (omits command-line args and env vars)."""

    pid: int = Field(ge=0)
    name: str
    status: str
    cpu_percent: float = Field(ge=0.0)
    memory_rss_bytes: int = Field(ge=0)
    memory_percent: float = Field(ge=0.0)
    num_threads: int = Field(ge=0)


class ListRunningProcessesInput(StrictToolModel):
    """Filter, sort, and bound running process summaries."""

    name_filter: str | None = Field(default=None, max_length=100)
    sort_by: Literal["memory", "cpu", "name", "pid"] = "memory"
    limit: int = Field(default=20, ge=1, le=100)


class ListRunningProcessesOutput(StrictToolModel):
    """Bounded summary of currently running OS processes."""

    total_processes: int = Field(ge=0)
    returned_count: int = Field(ge=0)
    processes: tuple[ProcessSummary, ...]


@runtime_checkable
class SystemInfoBackend(Protocol):
    """Injectable telemetry backend so tools remain fast and deterministic in tests."""

    def get_system_info(self) -> GetSystemInfoOutput: ...

    def get_resource_usage(self, sample_interval_seconds: float) -> GetResourceUsageOutput: ...

    def get_disk_usage(self, mount_point: str | None) -> GetDiskUsageOutput: ...

    def get_battery_status(self) -> GetBatteryStatusOutput: ...

    def get_network_status(self, include_loopback: bool) -> GetNetworkStatusOutput: ...

    def list_running_processes(
        self,
        *,
        name_filter: str | None,
        sort_by: Literal["memory", "cpu", "name", "pid"],
        limit: int,
    ) -> ListRunningProcessesOutput: ...


class PsutilSystemInfoBackend:
    """Default local telemetry backend powered by psutil and Python's platform module."""

    def get_system_info(self) -> GetSystemInfoOutput:
        boot_ts = psutil.boot_time()
        boot_dt = datetime.fromtimestamp(boot_ts, tz=UTC)
        uptime = max(0, int(time.time() - boot_ts))
        vm = psutil.virtual_memory()
        logical = psutil.cpu_count(logical=True) or 1
        physical = psutil.cpu_count(logical=False)
        return GetSystemInfoOutput(
            os_name=platform.system(),
            os_release=platform.release(),
            os_version=platform.version(),
            architecture=platform.architecture()[0],
            machine=platform.machine(),
            processor=platform.processor() or "Unknown",
            hostname=platform.node(),
            python_version=platform.python_version(),
            cpu_physical_cores=physical,
            cpu_logical_cores=logical,
            total_memory_bytes=int(vm.total),
            boot_time_utc=boot_dt.isoformat(),
            uptime_seconds=uptime,
        )

    def get_resource_usage(
        self,
        sample_interval_seconds: float,
    ) -> GetResourceUsageOutput:
        per_core = psutil.cpu_percent(interval=sample_interval_seconds, percpu=True)
        cpu_total = (
            round(sum(per_core) / len(per_core), 2)
            if per_core
            else float(psutil.cpu_percent(interval=0.0))
        )
        vm = psutil.virtual_memory()
        swap = psutil.swap_memory()
        return GetResourceUsageOutput(
            cpu_percent=min(100.0, max(0.0, cpu_total)),
            cpu_per_core_percent=tuple(min(100.0, max(0.0, round(float(v), 2))) for v in per_core),
            memory_total_bytes=int(vm.total),
            memory_available_bytes=int(vm.available),
            memory_used_bytes=int(vm.used),
            memory_percent=min(100.0, max(0.0, round(float(vm.percent), 2))),
            swap_total_bytes=int(swap.total),
            swap_used_bytes=int(swap.used),
            swap_percent=min(100.0, max(0.0, round(float(swap.percent), 2))),
        )

    def get_disk_usage(self, mount_point: str | None) -> GetDiskUsageOutput:
        partitions = psutil.disk_partitions(all=False)
        target_norm = mount_point.strip().rstrip("\\/").lower() if mount_point else None
        disks: list[DiskPartitionInfo] = []

        for part in partitions:
            if target_norm is not None:
                part_norm = part.mountpoint.strip().rstrip("\\/").lower()
                dev_norm = part.device.strip().rstrip("\\/").lower()
                if target_norm not in (part_norm, dev_norm):
                    continue
            try:
                usage = psutil.disk_usage(part.mountpoint)
            except PermissionError, OSError:
                continue
            disks.append(
                DiskPartitionInfo(
                    device=part.device,
                    mount_point=part.mountpoint,
                    filesystem_type=part.fstype or "unknown",
                    total_bytes=int(usage.total),
                    used_bytes=int(usage.used),
                    free_bytes=int(usage.free),
                    percent_used=round(float(usage.percent), 2),
                )
            )

        if target_norm is not None and not disks:
            raise ToolExecutionError(
                f"Drive or mount point '{mount_point}' was not found or is not accessible."
            )

        return GetDiskUsageOutput(disks=tuple(disks), disk_count=len(disks))

    def get_battery_status(self) -> GetBatteryStatusOutput:
        battery = psutil.sensors_battery()
        if battery is None:
            return GetBatteryStatusOutput(
                present=False,
                note="No battery detected on this system.",
            )

        raw_secs = battery.secsleft
        if raw_secs in (psutil.POWER_TIME_UNLIMITED, psutil.POWER_TIME_UNKNOWN) or (
            isinstance(raw_secs, (int, float)) and raw_secs < 0
        ):
            seconds_left: int | None = None
        else:
            seconds_left = int(raw_secs)

        return GetBatteryStatusOutput(
            present=True,
            percent=round(float(battery.percent), 2),
            power_plugged=bool(battery.power_plugged),
            seconds_left=seconds_left,
            note="Charging / AC power connected."
            if battery.power_plugged
            else "Running on battery power.",
        )

    def get_network_status(self, include_loopback: bool) -> GetNetworkStatusOutput:
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
        counters = psutil.net_io_counters()

        interfaces: list[NetworkInterfaceInfo] = []
        for name in sorted(addrs):
            if not include_loopback and ("loopback" in name.lower() or name == "lo"):
                continue
            ipv4: list[str] = []
            ipv6: list[str] = []
            for addr in addrs[name]:
                if addr.family == socket.AF_INET and addr.address:
                    if not include_loopback and addr.address.startswith("127."):
                        continue
                    ipv4.append(addr.address)
                elif addr.family == socket.AF_INET6 and addr.address:
                    if not include_loopback and addr.address == "::1":
                        continue
                    ipv6.append(addr.address)
            st = stats.get(name)
            interfaces.append(
                NetworkInterfaceInfo(
                    name=name,
                    is_up=bool(st.isup) if st is not None else False,
                    speed_mbps=max(0, int(st.speed)) if st is not None else 0,
                    mtu=max(0, int(st.mtu)) if st is not None else 0,
                    ipv4_addresses=tuple(ipv4),
                    ipv6_addresses=tuple(ipv6),
                )
            )

        active_count = sum(1 for iface in interfaces if iface.is_up)
        return GetNetworkStatusOutput(
            interfaces=tuple(interfaces),
            active_interface_count=active_count,
            bytes_sent=int(counters.bytes_sent) if counters else 0,
            bytes_recv=int(counters.bytes_recv) if counters else 0,
            packets_sent=int(counters.packets_sent) if counters else 0,
            packets_recv=int(counters.packets_recv) if counters else 0,
        )

    def list_running_processes(
        self,
        *,
        name_filter: str | None,
        sort_by: Literal["memory", "cpu", "name", "pid"],
        limit: int,
    ) -> ListRunningProcessesOutput:
        needle = name_filter.strip().lower() if name_filter else None
        collected: list[ProcessSummary] = []

        for proc in psutil.process_iter(
            attrs=(
                "pid",
                "name",
                "status",
                "cpu_percent",
                "memory_info",
                "memory_percent",
                "num_threads",
            )
        ):
            try:
                info = proc.info
                proc_name = str(info.get("name") or "")
                if needle is not None and needle not in proc_name.lower():
                    continue
                mem_info = info.get("memory_info")
                rss = int(mem_info.rss) if mem_info is not None else 0
                collected.append(
                    ProcessSummary(
                        pid=int(info.get("pid") or 0),
                        name=proc_name or f"pid-{info.get('pid')}",
                        status=str(info.get("status") or "unknown"),
                        cpu_percent=round(max(0.0, float(info.get("cpu_percent") or 0.0)), 2),
                        memory_rss_bytes=max(0, rss),
                        memory_percent=round(
                            max(0.0, float(info.get("memory_percent") or 0.0)),
                            2,
                        ),
                        num_threads=max(0, int(info.get("num_threads") or 0)),
                    )
                )
            except psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess:
                continue

        if sort_by == "memory":
            collected.sort(key=lambda p: (-p.memory_rss_bytes, p.pid))
        elif sort_by == "cpu":
            collected.sort(key=lambda p: (-p.cpu_percent, -p.memory_rss_bytes, p.pid))
        elif sort_by == "name":
            collected.sort(key=lambda p: (p.name.lower(), p.pid))
        else:
            collected.sort(key=lambda p: p.pid)

        trimmed = tuple(collected[:limit])
        return ListRunningProcessesOutput(
            total_processes=len(collected),
            returned_count=len(trimmed),
            processes=trimmed,
        )


class GetSystemInfoTool(BaseTool[GetSystemInfoInput, GetSystemInfoOutput]):
    """Return basic local OS, hardware, CPU core count, RAM total, and uptime."""

    def __init__(self, backend: SystemInfoBackend | None = None) -> None:
        self._backend = backend or PsutilSystemInfoBackend()
        self._metadata = ToolMetadata(
            name="get_system_info",
            description="Return basic local Windows OS, CPU, RAM total, and uptime details.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=5.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[GetSystemInfoInput]:
        return GetSystemInfoInput

    @property
    def output_model(self) -> type[GetSystemInfoOutput]:
        return GetSystemInfoOutput

    async def execute(self, params: GetSystemInfoInput) -> GetSystemInfoOutput:
        return await asyncio.to_thread(self._backend.get_system_info)


class GetResourceUsageTool(BaseTool[GetResourceUsageInput, GetResourceUsageOutput]):
    """Return live CPU, virtual memory, and swap usage metrics."""

    def __init__(self, backend: SystemInfoBackend | None = None) -> None:
        self._backend = backend or PsutilSystemInfoBackend()
        self._metadata = ToolMetadata(
            name="get_resource_usage",
            description="Return current CPU, RAM, and swap utilization percentages and bytes.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=5.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[GetResourceUsageInput]:
        return GetResourceUsageInput

    @property
    def output_model(self) -> type[GetResourceUsageOutput]:
        return GetResourceUsageOutput

    async def execute(self, params: GetResourceUsageInput) -> GetResourceUsageOutput:
        return await asyncio.to_thread(
            self._backend.get_resource_usage,
            params.sample_interval_seconds,
        )


class GetDiskUsageTool(BaseTool[GetDiskUsageInput, GetDiskUsageOutput]):
    """Return disk capacity and free storage space for local drives."""

    def __init__(self, backend: SystemInfoBackend | None = None) -> None:
        self._backend = backend or PsutilSystemInfoBackend()
        self._metadata = ToolMetadata(
            name="get_disk_usage",
            description="Return storage capacity, used space, and free space for local drives.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=5.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[GetDiskUsageInput]:
        return GetDiskUsageInput

    @property
    def output_model(self) -> type[GetDiskUsageOutput]:
        return GetDiskUsageOutput

    async def execute(self, params: GetDiskUsageInput) -> GetDiskUsageOutput:
        return await asyncio.to_thread(self._backend.get_disk_usage, params.mount_point)


class GetBatteryStatusTool(BaseTool[GetBatteryStatusInput, GetBatteryStatusOutput]):
    """Return battery percentage, charging status, and estimated remaining runtime."""

    def __init__(self, backend: SystemInfoBackend | None = None) -> None:
        self._backend = backend or PsutilSystemInfoBackend()
        self._metadata = ToolMetadata(
            name="get_battery_status",
            description=(
                "Return laptop battery charge percentage and AC power status where available."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=5.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[GetBatteryStatusInput]:
        return GetBatteryStatusInput

    @property
    def output_model(self) -> type[GetBatteryStatusOutput]:
        return GetBatteryStatusOutput

    async def execute(self, params: GetBatteryStatusInput) -> GetBatteryStatusOutput:
        return await asyncio.to_thread(self._backend.get_battery_status)


class GetNetworkStatusTool(BaseTool[GetNetworkStatusInput, GetNetworkStatusOutput]):
    """Return local network interface states, IP addresses, and I/O counters."""

    def __init__(self, backend: SystemInfoBackend | None = None) -> None:
        self._backend = backend or PsutilSystemInfoBackend()
        self._metadata = ToolMetadata(
            name="get_network_status",
            description="Return local network adapter up/down states, IPs, and traffic counters.",
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=5.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[GetNetworkStatusInput]:
        return GetNetworkStatusInput

    @property
    def output_model(self) -> type[GetNetworkStatusOutput]:
        return GetNetworkStatusOutput

    async def execute(self, params: GetNetworkStatusInput) -> GetNetworkStatusOutput:
        return await asyncio.to_thread(
            self._backend.get_network_status,
            params.include_loopback,
        )


class ListRunningProcessesTool(BaseTool[ListRunningProcessesInput, ListRunningProcessesOutput]):
    """Return a bounded, privacy-safe summary of running processes."""

    def __init__(self, backend: SystemInfoBackend | None = None) -> None:
        self._backend = backend or PsutilSystemInfoBackend()
        self._metadata = ToolMetadata(
            name="list_running_processes",
            description=(
                "List running OS processes with CPU and memory usage (omits command lines)."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
            max_output_chars=16000,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ListRunningProcessesInput]:
        return ListRunningProcessesInput

    @property
    def output_model(self) -> type[ListRunningProcessesOutput]:
        return ListRunningProcessesOutput

    async def execute(
        self,
        params: ListRunningProcessesInput,
    ) -> ListRunningProcessesOutput:
        return await asyncio.to_thread(
            self._backend.list_running_processes,
            name_filter=params.name_filter,
            sort_by=params.sort_by,
            limit=params.limit,
        )


def create_system_info_tools(
    backend: SystemInfoBackend | None = None,
) -> tuple[BaseTool, ...]:
    """Instantiate all 6 read-only system telemetry tools sharing one backend."""
    resolved = backend or PsutilSystemInfoBackend()
    return (
        GetSystemInfoTool(resolved),
        GetResourceUsageTool(resolved),
        GetDiskUsageTool(resolved),
        GetBatteryStatusTool(resolved),
        GetNetworkStatusTool(resolved),
        ListRunningProcessesTool(resolved),
    )
