"""Autonomous maintenance and self-healing tools: thermals, logs, fallback, caches, battery."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import socket
import sqlite3
import subprocess
import time
import winreg
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

import psutil
from pydantic import Field

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.dev_ops import LocalDevOpsBackend, _validate_dev_argv
from aura.tools.exceptions import ToolExecutionError
from aura.tools.os_controls import WindowsOSControlBackend
from aura.tools.path_security import (
    is_reparse_point_or_symlink,
    resolve_approved_path,
)

_SAFE_CACHE_DIR_NAMES = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".cache",
        "tmp",
        "temp",
    }
)


@dataclass(frozen=True)
class ThermalSample:
    sensor_name: str
    temperature_c: float


@dataclass(frozen=True)
class BatterySample:
    percent: float | None
    power_plugged: bool | None
    secs_left: int | None


@dataclass(frozen=True)
class NetworkLlmSample:
    internet_reachable: bool
    ollama_reachable: bool
    ollama_models: tuple[str, ...]
    offline_ready: bool
    detail: str


@runtime_checkable
class SelfHealingBackend(Protocol):
    """Injectable backend for thermal/battery telemetry, network/LLM probes, and power tweaks."""

    def read_thermals(self) -> tuple[ThermalSample, ...]: ...
    def read_battery(self) -> BatterySample: ...
    def probe_network_and_ollama(
        self,
        *,
        ollama_host: str,
        ollama_port: int,
        probe_host: str,
        probe_port: int,
    ) -> NetworkLlmSample: ...
    def apply_low_battery_power_tweaks(
        self,
        *,
        target_brightness: int,
        plan_query: str,
    ) -> list[str]: ...


class WindowsSelfHealingBackend:
    """Native Windows/Python backend for thermals, battery, Ollama probes, and power tweaks."""

    def __init__(self) -> None:
        self._os_ctrl = WindowsOSControlBackend()

    def read_thermals(self) -> tuple[ThermalSample, ...]:
        samples: list[ThermalSample] = []
        sensors_fn = getattr(psutil, "sensors_temperatures", None)
        if callable(sensors_fn):
            try:
                raw_sensors = sensors_fn(fahrenheit=False) or {}
                for group, entries in raw_sensors.items():
                    for idx, item in enumerate(entries or []):
                        val = getattr(item, "current", None)
                        if isinstance(val, (int, float)) and val > 0:
                            label = getattr(item, "label", "") or f"{group}_{idx}"
                            samples.append(
                                ThermalSample(
                                    sensor_name=f"{group}:{label}",
                                    temperature_c=round(float(val), 1),
                                )
                            )
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

        if not samples and os.name == "nt":
            script = (
                "$out = @(); "
                "$tz = Get-CimInstance -Namespace root/wmi "
                "-ClassName MSAcpi_ThermalZoneTemperature "
                "-ErrorAction SilentlyContinue; "
                "foreach ($t in $tz) { "
                "if ($t.CurrentTemperature -gt 0) { "
                "$c = [math]::Round(($t.CurrentTemperature / 10.0) - 273.15, 1); "
                "$out += @{ name='acpi_thermal'; temp_c=$c } } }; "
                "$gpu = Get-CimInstance -Namespace root/cimv2 -ClassName Win32_VideoController "
                "-ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Name; "
                "@{ sensors=$out; gpu=$gpu } | ConvertTo-Json -Compress"
            )
            try:
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
                if res.returncode == 0 and (res.stdout or "").strip():
                    data = json.loads(res.stdout.strip())
                    for s in data.get("sensors") or []:
                        if isinstance(s, dict) and isinstance(s.get("temp_c"), (int, float)):
                            samples.append(
                                ThermalSample(
                                    sensor_name=str(s.get("name", "acpi_thermal")),
                                    temperature_c=float(s["temp_c"]),
                                )
                            )
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

        return tuple(samples[:16])

    def read_battery(self) -> BatterySample:
        bat_fn = getattr(psutil, "sensors_battery", None)
        if not callable(bat_fn):
            return BatterySample(percent=None, power_plugged=None, secs_left=None)
        try:
            b = bat_fn()
        except Exception:
            return BatterySample(percent=None, power_plugged=None, secs_left=None)
        if b is None:
            return BatterySample(percent=None, power_plugged=None, secs_left=None)
        secs = None if b.secsleft in (-1, -2, None) else int(b.secsleft)
        return BatterySample(
            percent=round(float(b.percent), 1),
            power_plugged=bool(b.power_plugged),
            secs_left=secs,
        )

    def probe_network_and_ollama(
        self,
        *,
        ollama_host: str,
        ollama_port: int,
        probe_host: str,
        probe_port: int,
    ) -> NetworkLlmSample:
        net_ok = False
        try:
            with socket.create_connection((probe_host, probe_port), timeout=2.5):
                net_ok = True
        except OSError:
            net_ok = False

        ollama_ok = False
        models: list[str] = []
        try:
            with socket.create_connection((ollama_host, ollama_port), timeout=2.0):
                ollama_ok = True
        except OSError:
            ollama_ok = False

        if ollama_ok:
            try:
                import urllib.request

                url = f"http://{ollama_host}:{ollama_port}/api/tags"
                with urllib.request.urlopen(url, timeout=2.5) as resp:
                    payload = json.loads(resp.read().decode("utf-8", errors="replace"))
                    for m in payload.get("models") or []:
                        if isinstance(m, dict) and m.get("name"):
                            models.append(str(m["name"]))
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

        if net_ok and ollama_ok:
            detail = "Online with local Ollama runtime active."
        elif not net_ok and ollama_ok:
            detail = "Offline detected; local Ollama fallback is active and ready."
        elif net_ok and not ollama_ok:
            detail = "Online; local Ollama server is not currently listening."
        else:
            detail = "Offline and local Ollama server is unreachable."

        return NetworkLlmSample(
            internet_reachable=net_ok,
            ollama_reachable=ollama_ok,
            ollama_models=tuple(models[:15]),
            offline_ready=ollama_ok,
            detail=detail,
        )

    def apply_low_battery_power_tweaks(
        self,
        *,
        target_brightness: int,
        plan_query: str,
    ) -> list[str]:
        actions: list[str] = []
        try:
            self._os_ctrl.set_power_plan(plan_query)
            actions.append(f"Switched power plan to '{plan_query}'.")
        except ToolExecutionError as exc:
            actions.append(f"Power plan tweak skipped: {exc}")
        try:
            actual_b = self._os_ctrl.set_brightness(target_brightness)
            actions.append(f"Adjusted screen brightness to {actual_b}%.")
        except ToolExecutionError as exc:
            actions.append(f"Brightness tweak skipped: {exc}")
        return actions


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class CheckSystemThermalsAndWorkloadInput(StrictToolModel):
    """Inspect CPU/RAM load, thermal sensors, and top background processes (Item 21)."""

    cpu_warn_percent: float = Field(default=85.0, ge=10.0, le=100.0)
    ram_warn_percent: float = Field(default=85.0, ge=10.0, le=100.0)
    temp_warn_c: float = Field(default=85.0, ge=30.0, le=120.0)
    top_processes: int = Field(default=5, ge=1, le=20)


class ProcessLoadInfo(StrictToolModel):
    pid: int = Field(ge=1)
    name: str
    memory_mb: float = Field(ge=0.0)


class CheckSystemThermalsAndWorkloadOutput(StrictToolModel):
    cpu_percent: float = Field(ge=0.0, le=100.0)
    ram_percent: float = Field(ge=0.0, le=100.0)
    ram_available_mb: float = Field(ge=0.0)
    thermal_high_c: float | None = None
    sensors: dict[str, float] = Field(default_factory=dict)
    thermal_or_load_warning: bool = False
    warnings: tuple[str, ...] = ()
    top_memory_processes: tuple[ProcessLoadInfo, ...] = ()


class RotateAndCompressLogsInput(StrictToolModel):
    """Rotate log files into a compressed .zip archive and prune old archives (Item 22)."""

    directory: str | None = Field(
        default=None,
        min_length=1,
        max_length=600,
        description="Optional log directory; defaults to AURA's logs/data folder.",
    )
    max_file_kb: int = Field(default=512, ge=1, le=1048576)
    keep_archives: int = Field(default=10, ge=1, le=100)
    dry_run: bool = False


class RotateAndCompressLogsOutput(StrictToolModel):
    directory: str
    rotated_files: tuple[str, ...] = ()
    archive_path: str | None = None
    pruned_archives: tuple[str, ...] = ()
    bytes_archived: int = Field(ge=0)


class CheckNetworkAndLlmFallbackInput(StrictToolModel):
    """Check internet reachability and local Ollama offline fallback availability (Item 23)."""

    ollama_host: str = Field(default="127.0.0.1", min_length=1, max_length=120)
    ollama_port: int = Field(default=11434, ge=1, le=65535)
    probe_host: str = Field(default="1.1.1.1", min_length=1, max_length=120)
    probe_port: int = Field(default=443, ge=1, le=65535)


class CheckNetworkAndLlmFallbackOutput(StrictToolModel):
    internet_reachable: bool
    ollama_reachable: bool
    offline_ready: bool
    ollama_models: tuple[str, ...] = ()
    detail: str


class CleanTempAndStaleCachesInput(StrictToolModel):
    """Clean safe temp/cache directories when free disk space is low (Item 24)."""

    directory: str = Field(min_length=1, max_length=600)
    min_free_gb: float = Field(default=10.0, ge=0.0, le=10000.0)
    force_even_if_above_threshold: bool = False
    dry_run: bool = True


class CleanTempAndStaleCachesOutput(StrictToolModel):
    directory: str
    free_gb: float = Field(ge=0.0)
    threshold_triggered: bool
    dry_run: bool
    cleaned_paths: tuple[str, ...] = ()
    reclaimed_mb: float = Field(ge=0.0)


class CheckBatteryAndPowerSaverInput(StrictToolModel):
    """Check battery level and apply power tweaks when unplugged below threshold (Item 25)."""

    low_battery_threshold: float = Field(default=20.0, ge=1.0, le=100.0)
    apply_tweaks: bool = True
    target_brightness: int = Field(default=30, ge=0, le=100)
    power_plan_query: str = Field(default="Power Saver", min_length=2, max_length=80)


class CheckBatteryAndPowerSaverOutput(StrictToolModel):
    battery_present: bool
    battery_percent: float | None = None
    power_plugged: bool | None = None
    low_battery_unplugged: bool = False
    tweaks_applied: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Tool Implementations (Pass 1: Items 21-25)
# ---------------------------------------------------------------------------


class CheckSystemThermalsAndWorkloadTool(
    BaseTool[CheckSystemThermalsAndWorkloadInput, CheckSystemThermalsAndWorkloadOutput]
):
    def __init__(self, backend: SelfHealingBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="check_system_thermals_and_workload",
            description=(
                "Monitor CPU/RAM load, thermal sensors, and top memory processes to detect "
                "thermal or workload pressure."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=12.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CheckSystemThermalsAndWorkloadInput]:
        return CheckSystemThermalsAndWorkloadInput

    @property
    def output_model(self) -> type[CheckSystemThermalsAndWorkloadOutput]:
        return CheckSystemThermalsAndWorkloadOutput

    def _run_sync(
        self,
        params: CheckSystemThermalsAndWorkloadInput,
    ) -> CheckSystemThermalsAndWorkloadOutput:
        cpu_pct = min(100.0, max(0.0, round(float(psutil.cpu_percent(interval=0.1)), 1)))
        vm = psutil.virtual_memory()
        ram_pct = min(100.0, max(0.0, round(float(vm.percent), 1)))
        ram_avail_mb = max(0.0, round(float(vm.available) / (1024 * 1024), 1))

        samples = self._backend.read_thermals()
        sensor_map: dict[str, float] = {}
        for sample in samples:
            key = sample.sensor_name
            if key in sensor_map:
                suffix = 2
                while f"{key}_{suffix}" in sensor_map:
                    suffix += 1
                key = f"{key}_{suffix}"
            sensor_map[key] = float(sample.temperature_c)
        max_temp = max((float(s.temperature_c) for s in samples), default=None)

        warnings: list[str] = []
        if cpu_pct >= params.cpu_warn_percent:
            warnings.append(f"CPU load {cpu_pct}% >= {params.cpu_warn_percent}%.")
        if ram_pct >= params.ram_warn_percent:
            warnings.append(f"RAM usage {ram_pct}% >= {params.ram_warn_percent}%.")
        if max_temp is not None and max_temp >= params.temp_warn_c:
            warnings.append(f"Thermal reading {max_temp}°C >= {params.temp_warn_c}°C.")

        procs: list[ProcessLoadInfo] = []
        for p in psutil.process_iter(attrs=["pid", "name", "memory_info"]):
            try:
                info = p.info
                if int(info.get("pid") or 0) <= 0:
                    continue
                mem = info.get("memory_info")
                rss_mb = round(float(mem.rss) / (1024 * 1024), 1) if mem else 0.0
                procs.append(
                    ProcessLoadInfo(
                        pid=int(info["pid"]),
                        name=str(info.get("name") or "unknown"),
                        memory_mb=rss_mb,
                    )
                )
            except psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess:
                continue
        procs.sort(key=lambda item: item.memory_mb, reverse=True)

        return CheckSystemThermalsAndWorkloadOutput(
            cpu_percent=cpu_pct,
            ram_percent=ram_pct,
            ram_available_mb=ram_avail_mb,
            thermal_high_c=max_temp,
            sensors=sensor_map,
            thermal_or_load_warning=bool(warnings),
            warnings=tuple(warnings),
            top_memory_processes=tuple(procs[: params.top_processes]),
        )

    async def execute(
        self,
        params: CheckSystemThermalsAndWorkloadInput,
    ) -> CheckSystemThermalsAndWorkloadOutput:
        return await asyncio.to_thread(self._run_sync, params)


class RotateAndCompressLogsTool(BaseTool[RotateAndCompressLogsInput, RotateAndCompressLogsOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        default_log_dir: Path,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._default_log_dir = default_log_dir
        self._metadata = ToolMetadata(
            name="rotate_and_compress_logs",
            description=(
                "Rotate and ZIP-compress log files in AURA's log directory or an approved "
                "folder while pruning old archive bundles."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[RotateAndCompressLogsInput]:
        return RotateAndCompressLogsInput

    @property
    def output_model(self) -> type[RotateAndCompressLogsOutput]:
        return RotateAndCompressLogsOutput

    def _run_sync(self, params: RotateAndCompressLogsInput) -> RotateAndCompressLogsOutput:
        if params.directory is not None:
            log_dir = resolve_approved_path(params.directory, self._approved_dirs, must_exist=True)
        else:
            log_dir = self._default_log_dir
            if not log_dir.exists():
                return RotateAndCompressLogsOutput(
                    directory=str(log_dir),
                    bytes_archived=0,
                )

        if not log_dir.is_dir():
            raise ToolExecutionError(f"Log path '{log_dir}' is not a directory.")

        min_bytes = params.max_file_kb * 1024
        candidates: list[Path] = []
        for entry in sorted(log_dir.iterdir(), key=lambda p: p.name.lower()):
            if not entry.is_file() or entry.suffix.lower() != ".log":
                continue
            if is_reparse_point_or_symlink(entry, fail_closed=True):
                continue
            if entry.stat().st_size >= min_bytes:
                candidates.append(entry)

        total_bytes = sum(p.stat().st_size for p in candidates)
        archive_path: str | None = None
        if candidates:
            stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
            zip_file = log_dir / f"logs_archive_{stamp}.zip"
            if not params.dry_run:
                with zipfile.ZipFile(zip_file, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    for src in candidates:
                        zf.write(src, arcname=src.name)
                        src.unlink()
            archive_path = str(zip_file)

        existing_archives = sorted(
            (
                p
                for p in log_dir.glob("logs_archive_*.zip")
                if p.is_file() and not is_reparse_point_or_symlink(p, fail_closed=True)
            ),
            key=lambda p: p.name,
        )
        pruned: list[str] = []
        excess = max(0, len(existing_archives) - params.keep_archives)
        for old_zip in existing_archives[:excess]:
            pruned.append(str(old_zip))
            if not params.dry_run:
                old_zip.unlink()

        return RotateAndCompressLogsOutput(
            directory=str(log_dir),
            rotated_files=tuple(str(p) for p in candidates),
            archive_path=archive_path,
            pruned_archives=tuple(pruned),
            bytes_archived=total_bytes,
        )

    async def execute(self, params: RotateAndCompressLogsInput) -> RotateAndCompressLogsOutput:
        return await asyncio.to_thread(self._run_sync, params)


class CheckNetworkAndLlmFallbackTool(
    BaseTool[CheckNetworkAndLlmFallbackInput, CheckNetworkAndLlmFallbackOutput]
):
    def __init__(self, backend: SelfHealingBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="check_network_and_llm_fallback",
            description=(
                "Detect internet connectivity drops and verify local Ollama offline model "
                "fallback readiness."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CheckNetworkAndLlmFallbackInput]:
        return CheckNetworkAndLlmFallbackInput

    @property
    def output_model(self) -> type[CheckNetworkAndLlmFallbackOutput]:
        return CheckNetworkAndLlmFallbackOutput

    async def execute(
        self,
        params: CheckNetworkAndLlmFallbackInput,
    ) -> CheckNetworkAndLlmFallbackOutput:
        sample = await asyncio.to_thread(
            self._backend.probe_network_and_ollama,
            ollama_host=params.ollama_host,
            ollama_port=params.ollama_port,
            probe_host=params.probe_host,
            probe_port=params.probe_port,
        )
        return CheckNetworkAndLlmFallbackOutput(
            internet_reachable=sample.internet_reachable,
            ollama_reachable=sample.ollama_reachable,
            offline_ready=sample.offline_ready,
            ollama_models=sample.ollama_models,
            detail=sample.detail,
        )


class CleanTempAndStaleCachesTool(
    BaseTool[CleanTempAndStaleCachesInput, CleanTempAndStaleCachesOutput]
):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="clean_temp_and_stale_caches",
            description=(
                "Clean safe temporary and cache folders (__pycache__, .pytest_cache, .ruff_cache, "
                "tmp) in an approved directory when free disk space is below threshold."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CleanTempAndStaleCachesInput]:
        return CleanTempAndStaleCachesInput

    @property
    def output_model(self) -> type[CleanTempAndStaleCachesOutput]:
        return CleanTempAndStaleCachesOutput

    @staticmethod
    def _dir_size_bytes(path: Path) -> int:
        total = 0
        for root, dirs, files in os.walk(path):
            dirs[:] = [d for d in dirs if not is_reparse_point_or_symlink(Path(root) / d)]
            for fn in files:
                fp = Path(root) / fn
                if is_reparse_point_or_symlink(fp):
                    continue
                try:
                    total += fp.stat().st_size
                except OSError:
                    continue
        return total

    def _run_sync(self, params: CleanTempAndStaleCachesInput) -> CleanTempAndStaleCachesOutput:
        root = resolve_approved_path(params.directory, self._approved_dirs, must_exist=True)
        if not root.is_dir():
            raise ToolExecutionError(f"Path '{root}' is not a directory.")

        usage = shutil.disk_usage(root)
        free_gb = round(float(usage.free) / (1024**3), 2)
        triggered = params.force_even_if_above_threshold or (free_gb < params.min_free_gb)

        if not triggered:
            return CleanTempAndStaleCachesOutput(
                directory=str(root),
                free_gb=free_gb,
                threshold_triggered=False,
                dry_run=params.dry_run,
                reclaimed_mb=0.0,
            )

        cleaned: list[str] = []
        reclaimed_bytes = 0
        for dirpath, dirnames, _ in os.walk(root, topdown=True):
            current = Path(dirpath)
            keep_dirs: list[str] = []
            for dname in sorted(dirnames):
                cand = current / dname
                if is_reparse_point_or_symlink(cand, fail_closed=True):
                    continue
                if dname.lower() in _SAFE_CACHE_DIR_NAMES:
                    sz = self._dir_size_bytes(cand)
                    reclaimed_bytes += sz
                    cleaned.append(str(cand))
                    if not params.dry_run:
                        shutil.rmtree(cand, ignore_errors=False)
                else:
                    keep_dirs.append(dname)
            dirnames[:] = keep_dirs

        return CleanTempAndStaleCachesOutput(
            directory=str(root),
            free_gb=free_gb,
            threshold_triggered=True,
            dry_run=params.dry_run,
            cleaned_paths=tuple(cleaned),
            reclaimed_mb=round(reclaimed_bytes / (1024 * 1024), 2),
        )

    async def execute(
        self,
        params: CleanTempAndStaleCachesInput,
    ) -> CleanTempAndStaleCachesOutput:
        return await asyncio.to_thread(self._run_sync, params)


class CheckBatteryAndPowerSaverTool(
    BaseTool[CheckBatteryAndPowerSaverInput, CheckBatteryAndPowerSaverOutput]
):
    def __init__(self, backend: SelfHealingBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="check_battery_and_power_saver",
            description=(
                "Check battery percentage and AC status, and activate power-saving tweaks "
                "(power plan + brightness) when unplugged below the threshold (default 20%)."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CheckBatteryAndPowerSaverInput]:
        return CheckBatteryAndPowerSaverInput

    @property
    def output_model(self) -> type[CheckBatteryAndPowerSaverOutput]:
        return CheckBatteryAndPowerSaverOutput

    async def execute(
        self,
        params: CheckBatteryAndPowerSaverInput,
    ) -> CheckBatteryAndPowerSaverOutput:
        bat = await asyncio.to_thread(self._backend.read_battery)
        if bat.percent is None:
            return CheckBatteryAndPowerSaverOutput(
                battery_present=False,
                battery_percent=None,
                power_plugged=bat.power_plugged,
                low_battery_unplugged=False,
                tweaks_applied=(),
            )

        is_low_unplugged = (bat.power_plugged is False) and (
            bat.percent <= params.low_battery_threshold
        )
        applied: list[str] = []
        if is_low_unplugged and params.apply_tweaks:
            applied = await asyncio.to_thread(
                self._backend.apply_low_battery_power_tweaks,
                target_brightness=params.target_brightness,
                plan_query=params.power_plan_query,
            )

        return CheckBatteryAndPowerSaverOutput(
            battery_present=True,
            battery_percent=bat.percent,
            power_plugged=bat.power_plugged,
            low_battery_unplugged=is_low_unplugged,
            tweaks_applied=tuple(applied),
        )


@dataclass(frozen=True)
class StartupEntryInfo:
    name: str
    command: str
    source: str
    is_microsoft_or_system: bool


class RunWithRetryFallbackInput(StrictToolModel):
    """Run a dev command with retries, backoff, and optional fallback command (Item 26)."""

    command: tuple[str, ...] = Field(min_length=1, max_length=24)
    fallback_command: tuple[str, ...] | None = Field(default=None, min_length=1, max_length=24)
    directory: str | None = Field(default=None, min_length=1, max_length=600)
    max_attempts: int = Field(default=3, ge=1, le=5)
    backoff_seconds: float = Field(default=0.25, ge=0.0, le=5.0)
    timeout_seconds: float = Field(default=30.0, gt=0.5, le=120.0)


class RunWithRetryFallbackOutput(StrictToolModel):
    succeeded: bool
    used_fallback: bool = False
    attempts_made: int = Field(ge=1)
    exit_code: int
    stdout: str = ""
    stderr: str = ""


class CreateRollingBackupInput(StrictToolModel):
    """Create a timestamped rolling ZIP backup and prune old snapshots (Item 27)."""

    source_path: str = Field(min_length=1, max_length=600)
    backup_directory: str = Field(min_length=1, max_length=600)
    label: str = Field(default="snapshot", min_length=1, max_length=64)
    keep_snapshots: int = Field(default=7, ge=1, le=100)


class CreateRollingBackupOutput(StrictToolModel):
    source_path: str
    backup_path: str
    files_backed_up: int = Field(ge=0)
    pruned_backups: tuple[str, ...] = ()
    bytes_written: int = Field(ge=0)


class VerifyAndRepairSqliteDbsInput(StrictToolModel):
    """Verify SQLite integrity, remove stale lock files, and optionally vacuum (Item 28)."""

    directory: str = Field(min_length=1, max_length=600)
    recursive: bool = True
    clean_stale_locks: bool = True
    run_vacuum: bool = False
    dry_run: bool = True


class SqliteCheckResult(StrictToolModel):
    db_path: str
    integrity_ok: bool
    detail: str
    cleaned_locks: tuple[str, ...] = ()
    repaired: bool = False


class VerifyAndRepairSqliteDbsOutput(StrictToolModel):
    directory: str
    dry_run: bool
    databases_checked: int = Field(ge=0)
    healthy_count: int = Field(ge=0)
    results: tuple[SqliteCheckResult, ...] = ()


class AuditStartupProgramsInput(StrictToolModel):
    """Inspect Windows startup entries and recent boot/shutdown history (Item 29)."""

    include_system_entries: bool = False


class AuditStartupProgramsOutput(StrictToolModel):
    startup_entries: tuple[StartupEntryInfo, ...] = ()
    non_system_count: int = Field(ge=0)
    recent_boot_events: tuple[str, ...] = ()


class ManageSubModuleHealthInput(StrictToolModel):
    """Check health or restart a managed sub-module/service without killing AURA (Item 30)."""

    action: Literal["status", "restart_ollama", "restart_process_by_name"] = "status"
    process_name: str | None = Field(default=None, min_length=1, max_length=120)
    ollama_host: str = Field(default="127.0.0.1", min_length=1, max_length=120)
    ollama_port: int = Field(default=11434, ge=1, le=65535)


class ManageSubModuleHealthOutput(StrictToolModel):
    action: str
    succeeded: bool
    ollama_reachable: bool
    detail: str


class RunWithRetryFallbackTool(BaseTool[RunWithRetryFallbackInput, RunWithRetryFallbackOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        cmd_backend: LocalDevOpsBackend | None = None,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._cmd_backend = cmd_backend or LocalDevOpsBackend()
        self._metadata = ToolMetadata(
            name="run_with_retry_fallback",
            description=(
                "Run a dev command with automatic retries, backoff, and optional fallback command "
                "before surfacing a failure."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=True,
            timeout_seconds=150.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[RunWithRetryFallbackInput]:
        return RunWithRetryFallbackInput

    @property
    def output_model(self) -> type[RunWithRetryFallbackOutput]:
        return RunWithRetryFallbackOutput

    def _run_sync(self, params: RunWithRetryFallbackInput) -> RunWithRetryFallbackOutput:
        if not self._approved_dirs:
            raise ToolExecutionError("No approved directories configured.")
        cwd = (
            resolve_approved_path(params.directory, self._approved_dirs, must_exist=True)
            if params.directory
            else resolve_approved_path(
                str(self._approved_dirs[0]), self._approved_dirs, must_exist=True
            )
        )
        primary_argv = _validate_dev_argv(params.command)
        last_res = None
        attempts = 0
        for attempt in range(1, params.max_attempts + 1):
            attempts = attempt
            last_res = self._cmd_backend.run_process(
                primary_argv, cwd=cwd, timeout_seconds=params.timeout_seconds
            )
            if last_res.exit_code == 0:
                return RunWithRetryFallbackOutput(
                    succeeded=True,
                    used_fallback=False,
                    attempts_made=attempts,
                    exit_code=0,
                    stdout=last_res.stdout,
                    stderr=last_res.stderr,
                )
            if attempt < params.max_attempts and params.backoff_seconds > 0:
                time.sleep(params.backoff_seconds)

        if params.fallback_command is not None:
            fb_argv = _validate_dev_argv(params.fallback_command)
            fb_res = self._cmd_backend.run_process(
                fb_argv, cwd=cwd, timeout_seconds=params.timeout_seconds
            )
            return RunWithRetryFallbackOutput(
                succeeded=(fb_res.exit_code == 0),
                used_fallback=True,
                attempts_made=attempts + 1,
                exit_code=fb_res.exit_code,
                stdout=fb_res.stdout,
                stderr=fb_res.stderr,
            )

        if not (last_res is not None):
            raise ToolExecutionError("Invariant failed: last_res is not None")
        return RunWithRetryFallbackOutput(
            succeeded=False,
            used_fallback=False,
            attempts_made=attempts,
            exit_code=last_res.exit_code,
            stdout=last_res.stdout,
            stderr=last_res.stderr,
        )

    async def execute(self, params: RunWithRetryFallbackInput) -> RunWithRetryFallbackOutput:
        return await asyncio.to_thread(self._run_sync, params)


class CreateRollingBackupTool(BaseTool[CreateRollingBackupInput, CreateRollingBackupOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="create_rolling_backup",
            description=(
                "Create a timestamped rolling ZIP backup of an approved file or folder and prune "
                "older snapshots beyond keep_snapshots."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=60.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CreateRollingBackupInput]:
        return CreateRollingBackupInput

    @property
    def output_model(self) -> type[CreateRollingBackupOutput]:
        return CreateRollingBackupOutput

    def _run_sync(self, params: CreateRollingBackupInput) -> CreateRollingBackupOutput:
        src = resolve_approved_path(params.source_path, self._approved_dirs, must_exist=True)
        bdir = resolve_approved_path(params.backup_directory, self._approved_dirs, must_exist=False)
        bdir.mkdir(parents=True, exist_ok=True)

        safe_label = (
            "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in params.label).strip("_")
            or "snap"
        )
        stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
        out_zip = bdir / f"{safe_label}_{stamp}.zip"
        bdir_resolved = bdir.resolve()

        count = 0
        with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if src.is_file():
                zf.write(src, arcname=src.name)
                count = 1
            else:
                for root, dirs, files in os.walk(src):
                    dirs[:] = [
                        d
                        for d in sorted(dirs)
                        if d not in {".git", ".venv", "__pycache__", "node_modules"}
                        and not is_reparse_point_or_symlink(Path(root) / d, fail_closed=True)
                    ]
                    for fn in sorted(files):
                        fp = Path(root) / fn
                        if is_reparse_point_or_symlink(fp, fail_closed=True):
                            continue
                        if fp.resolve().parent == bdir_resolved:
                            continue
                        zf.write(fp, arcname=str(fp.relative_to(src)))
                        count += 1

        existing = sorted(
            (p for p in bdir.glob(f"{safe_label}_*.zip") if p.is_file()),
            key=lambda p: p.name,
        )
        pruned: list[str] = []
        excess = max(0, len(existing) - params.keep_snapshots)
        for old_p in existing[:excess]:
            pruned.append(str(old_p))
            old_p.unlink()

        return CreateRollingBackupOutput(
            source_path=str(src),
            backup_path=str(out_zip),
            files_backed_up=count,
            pruned_backups=tuple(pruned),
            bytes_written=out_zip.stat().st_size,
        )

    async def execute(self, params: CreateRollingBackupInput) -> CreateRollingBackupOutput:
        return await asyncio.to_thread(self._run_sync, params)


class VerifyAndRepairSqliteDbsTool(
    BaseTool[VerifyAndRepairSqliteDbsInput, VerifyAndRepairSqliteDbsOutput]
):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="verify_and_repair_sqlite_dbs",
            description=(
                "Verify SQLite integrity (PRAGMA integrity_check), clean stale lock files, "
                "and optionally run VACUUM/checkpoint."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=45.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[VerifyAndRepairSqliteDbsInput]:
        return VerifyAndRepairSqliteDbsInput

    @property
    def output_model(self) -> type[VerifyAndRepairSqliteDbsOutput]:
        return VerifyAndRepairSqliteDbsOutput

    def _run_sync(self, params: VerifyAndRepairSqliteDbsInput) -> VerifyAndRepairSqliteDbsOutput:
        root = resolve_approved_path(params.directory, self._approved_dirs, must_exist=True)
        if not root.is_dir():
            raise ToolExecutionError(f"Path '{root}' is not a directory.")

        db_files: list[Path] = []
        lock_files: list[Path] = []
        walker = (
            os.walk(root)
            if params.recursive
            else [(str(root), [], [p.name for p in root.iterdir()])]
        )
        for dirpath, dirs, files in walker:
            cur = Path(dirpath)
            dirs[:] = [
                d
                for d in dirs
                if d not in {".git", ".venv", "node_modules", "__pycache__"}
                and not is_reparse_point_or_symlink(cur / d, fail_closed=True)
            ]
            for fn in sorted(files):
                fp = cur / fn
                if is_reparse_point_or_symlink(fp, fail_closed=True):
                    continue
                low = fn.lower()
                if low.endswith((".db", ".sqlite", ".sqlite3")):
                    db_files.append(fp)
                elif low.endswith(".lock"):
                    lock_files.append(fp)

        results: list[SqliteCheckResult] = []
        healthy = 0
        for db_path in sorted(db_files):
            stale_for_db: list[str] = []
            if params.clean_stale_locks:
                for lf in lock_files:
                    if lf.parent == db_path.parent and lf.stem.lower().startswith(
                        db_path.stem.lower()
                    ):
                        stale_for_db.append(str(lf))
                        if not params.dry_run:
                            try:
                                lf.unlink()
                            except OSError:
                                logging.getLogger(__name__).debug(
                                    "Suppressed non-fatal exception", exc_info=True
                                )

            ok = False
            detail = ""
            repaired = False
            try:
                conn = sqlite3.connect(str(db_path), timeout=5.0)
                try:
                    rows = conn.execute("PRAGMA integrity_check;").fetchall()
                    msgs = [str(r[0]) for r in rows if r]
                    ok = len(msgs) == 1 and msgs[0].lower() == "ok"
                    detail = "; ".join(msgs) if msgs else "empty check"
                    if ok and params.run_vacuum and not params.dry_run:
                        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
                        conn.execute("VACUUM;")
                        repaired = True
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                detail = f"SQLite error: {exc}"

            if ok:
                healthy += 1
            if not repaired and stale_for_db and not params.dry_run:
                repaired = True

            results.append(
                SqliteCheckResult(
                    db_path=str(db_path),
                    integrity_ok=ok,
                    detail=detail,
                    cleaned_locks=tuple(stale_for_db),
                    repaired=repaired,
                )
            )

        return VerifyAndRepairSqliteDbsOutput(
            directory=str(root),
            dry_run=params.dry_run,
            databases_checked=len(results),
            healthy_count=healthy,
            results=tuple(results),
        )

    async def execute(
        self,
        params: VerifyAndRepairSqliteDbsInput,
    ) -> VerifyAndRepairSqliteDbsOutput:
        return await asyncio.to_thread(self._run_sync, params)


class AuditStartupProgramsTool(BaseTool[AuditStartupProgramsInput, AuditStartupProgramsOutput]):
    def __init__(self) -> None:
        self._metadata = ToolMetadata(
            name="audit_startup_programs",
            description=(
                "Audit Windows startup programs and recent boot/shutdown history to spot heavy "
                "startup entries."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[AuditStartupProgramsInput]:
        return AuditStartupProgramsInput

    @property
    def output_model(self) -> type[AuditStartupProgramsOutput]:
        return AuditStartupProgramsOutput

    def _run_sync(self, params: AuditStartupProgramsInput) -> AuditStartupProgramsOutput:
        entries: list[StartupEntryInfo] = []
        run_keys = (
            (
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                r"HKCU\Run",
            ),
            (
                winreg.HKEY_LOCAL_MACHINE,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                r"HKLM\Run",
            ),
        )
        for hive, subkey, label in run_keys:
            try:
                with winreg.OpenKey(hive, subkey, 0, winreg.KEY_READ) as k:
                    idx = 0
                    while True:
                        try:
                            val_name, val_data, _ = winreg.EnumValue(k, idx)
                            idx += 1
                        except OSError:
                            break
                        cmd_str = str(val_data)
                        low = (str(val_name) + " " + cmd_str).lower()
                        is_sys = "microsoft" in low or "windows" in low or "securityhealth" in low
                        if is_sys and not params.include_system_entries:
                            continue
                        entries.append(
                            StartupEntryInfo(
                                name=str(val_name),
                                command=cmd_str,
                                source=label,
                                is_microsoft_or_system=is_sys,
                            )
                        )
            except OSError:
                continue

        boot_events: list[str] = []
        if os.name == "nt":
            ps = (
                "Get-WinEvent -FilterHashtable @{LogName='System'; Id=@(6005,6006,6009,12,13)} "
                "-MaxEvents 5 -ErrorAction SilentlyContinue | ForEach-Object { "
                "$_.TimeCreated.ToString('o') + ' | Id=' + $_.Id + ' | ' + "
                "$m = ($_.Message -replace '\\s+',' '); "
                "$m.Substring(0, [Math]::Min(90, $m.Length)) }"
            )
            try:
                res = subprocess.run(
                    ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
                if res.returncode == 0 and res.stdout:
                    boot_events = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()][:5]
            except Exception:
                logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)

        non_sys = sum(1 for e in entries if not e.is_microsoft_or_system)
        return AuditStartupProgramsOutput(
            startup_entries=tuple(entries[:30]),
            non_system_count=non_sys,
            recent_boot_events=tuple(boot_events),
        )

    async def execute(self, params: AuditStartupProgramsInput) -> AuditStartupProgramsOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ManageSubModuleHealthTool(BaseTool[ManageSubModuleHealthInput, ManageSubModuleHealthOutput]):
    def __init__(
        self,
        backend: SelfHealingBackend,
        protected_processes: Iterable[str] = (),
    ) -> None:
        self._backend = backend
        self._protected = frozenset(p.lower() for p in protected_processes)
        self._metadata = ToolMetadata(
            name="manage_sub_module_health",
            description=(
                "Check sub-module health or restart a non-protected sub-module/service without "
                "terminating the main AURA session."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.SYSTEM_ACTION,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=25.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageSubModuleHealthInput]:
        return ManageSubModuleHealthInput

    @property
    def output_model(self) -> type[ManageSubModuleHealthOutput]:
        return ManageSubModuleHealthOutput

    def _run_sync(self, params: ManageSubModuleHealthInput) -> ManageSubModuleHealthOutput:
        probe = self._backend.probe_network_and_ollama(
            ollama_host=params.ollama_host,
            ollama_port=params.ollama_port,
            probe_host="1.1.1.1",
            probe_port=443,
        )
        if params.action == "status":
            return ManageSubModuleHealthOutput(
                action="status",
                succeeded=True,
                ollama_reachable=probe.ollama_reachable,
                detail=f"Main session healthy; {probe.detail}",
            )

        if params.action == "restart_ollama":
            for proc in psutil.process_iter(["pid", "name"]):
                try:
                    pname = (proc.info.get("name") or "").lower()
                    if pname == "ollama.exe" and int(proc.info["pid"]) != os.getpid():
                        proc.terminate()
                        proc.wait(timeout=4.0)
                except psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired:
                    continue
            try:
                subprocess.Popen(
                    ["ollama", "serve"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                time.sleep(1.0)
                after = self._backend.probe_network_and_ollama(
                    ollama_host=params.ollama_host,
                    ollama_port=params.ollama_port,
                    probe_host="1.1.1.1",
                    probe_port=443,
                )
                return ManageSubModuleHealthOutput(
                    action="restart_ollama",
                    succeeded=after.ollama_reachable,
                    ollama_reachable=after.ollama_reachable,
                    detail=f"Restarted Ollama service; {after.detail}",
                )
            except OSError as exc:
                raise ToolExecutionError(f"Failed to restart Ollama: {exc}") from exc

        if not params.process_name:
            raise ToolExecutionError("process_name is required for restart_process_by_name.")
        target_low = params.process_name.strip().lower().removesuffix(".exe")
        if target_low in self._protected or f"{target_low}.exe" in self._protected:
            raise ToolExecutionError(
                f"Refusing to restart protected process '{params.process_name}'."
            )

        restarted = 0
        for proc in psutil.process_iter(["pid", "name"]):
            try:
                pid = int(proc.info["pid"])
                if pid <= 4 or pid == os.getpid():
                    continue
                pname = (proc.info.get("name") or "").lower().removesuffix(".exe")
                if pname == target_low:
                    proc.terminate()
                    proc.wait(timeout=4.0)
                    restarted += 1
            except psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired:
                continue

        return ManageSubModuleHealthOutput(
            action="restart_process_by_name",
            succeeded=True,
            ollama_reachable=probe.ollama_reachable,
            detail=(
                f"Stopped {restarted} instance(s) of '{params.process_name}' "
                "without affecting AURA."
            ),
        )

    async def execute(
        self,
        params: ManageSubModuleHealthInput,
    ) -> ManageSubModuleHealthOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_self_healing_pass1_tools(
    *,
    approved_directories: Iterable[Path],
    default_log_dir: Path,
    backend: SelfHealingBackend | None = None,
) -> tuple[Tool, ...]:
    """Create Section 3 Pass 1 maintenance tools (Items 21-25)."""
    active_backend = backend or WindowsSelfHealingBackend()
    return (
        CheckSystemThermalsAndWorkloadTool(active_backend),
        RotateAndCompressLogsTool(approved_directories, default_log_dir),
        CheckNetworkAndLlmFallbackTool(active_backend),
        CleanTempAndStaleCachesTool(approved_directories),
        CheckBatteryAndPowerSaverTool(active_backend),
    )


def create_self_healing_pass2_tools(
    *,
    approved_directories: Iterable[Path],
    protected_processes: Iterable[str] = (),
    backend: SelfHealingBackend | None = None,
) -> tuple[Tool, ...]:
    """Create Section 3 Pass 2 maintenance tools (Items 26-30)."""
    active_backend = backend or WindowsSelfHealingBackend()
    return (
        RunWithRetryFallbackTool(approved_directories),
        CreateRollingBackupTool(approved_directories),
        VerifyAndRepairSqliteDbsTool(approved_directories),
        AuditStartupProgramsTool(),
        ManageSubModuleHealthTool(active_backend, protected_processes),
    )
