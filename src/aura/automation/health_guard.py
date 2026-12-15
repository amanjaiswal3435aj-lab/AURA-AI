"""Proactive system health, battery guard, and safe one-click cleanup suggestions."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

import psutil

logger = logging.getLogger(__name__)


class AlertSeverity(StrEnum):
    """Severity levels for proactive system health alerts."""

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"


@dataclass(frozen=True, slots=True)
class ProcessSample:
    """Resource usage sample for a single OS process."""

    pid: int
    name: str
    cpu_percent: float
    memory_mb: float


@dataclass(frozen=True, slots=True)
class SystemMetricsSnapshot:
    """Point-in-time CPU, RAM, disk, battery, and process telemetry."""

    cpu_percent: float
    ram_percent: float
    disk_used_percent: float
    disk_free_gb: float
    battery_percent: float | None = None
    power_plugged: bool | None = None
    processes: tuple[ProcessSample, ...] = ()
    captured_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class HealthAlert:
    """Proactive alert emitted when a threshold is breached."""

    code: str
    severity: AlertSeverity
    title: str
    detail: str


@dataclass(frozen=True, slots=True)
class CleanupSuggestion:
    """Actionable, permission-tiered remediation suggestion."""

    action_id: str
    title: str
    risk_tier: str
    estimated_reclaim_mb: float
    target_paths: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class HealthReport:
    """Combined snapshot, alerts, and safe cleanup actions."""

    snapshot: SystemMetricsSnapshot
    alerts: list[HealthAlert] = field(default_factory=list)
    suggestions: list[CleanupSuggestion] = field(default_factory=list)


def _dir_size_mb(paths: Sequence[Path]) -> float:
    total_bytes = 0
    for root in paths:
        if not root.exists():
            continue
        for item in root.rglob("*"):
            if item.is_file():
                try:
                    total_bytes += item.stat().st_size
                except OSError as exc:
                    logger.debug("Skipping unreadable temp file %s: %s", item, exc)
    return round(total_bytes / (1024 * 1024), 2)


class SystemHealthGuard:
    """Monitors CPU, RAM, disk, battery, and runaway processes with safe cleanup previews."""

    def __init__(
        self,
        *,
        cpu_warn_pct: float = 85.0,
        ram_warn_pct: float = 85.0,
        disk_warn_pct: float = 85.0,
        disk_min_free_gb: float = 15.0,
        battery_low_pct: float = 20.0,
        runaway_proc_cpu_pct: float = 65.0,
        runaway_proc_ram_mb: float = 2048.0,
    ) -> None:
        self.cpu_warn_pct = cpu_warn_pct
        self.ram_warn_pct = ram_warn_pct
        self.disk_warn_pct = disk_warn_pct
        self.disk_min_free_gb = disk_min_free_gb
        self.battery_low_pct = battery_low_pct
        self.runaway_proc_cpu_pct = runaway_proc_cpu_pct
        self.runaway_proc_ram_mb = runaway_proc_ram_mb

    def collect_snapshot(self, disk_path: str | Path = ".") -> SystemMetricsSnapshot:
        """Collect a live system telemetry snapshot via psutil."""
        cpu = psutil.cpu_percent(interval=0.05)
        mem = psutil.virtual_memory().percent
        disk = psutil.disk_usage(str(Path(disk_path).resolve()))
        battery = psutil.sensors_battery()

        samples: list[ProcessSample] = []
        for proc in psutil.process_iter(["pid", "name", "cpu_percent", "memory_info"]):
            try:
                info = proc.info
                mem_info = info.get("memory_info")
                mem_mb = round((mem_info.rss / (1024 * 1024)) if mem_info else 0.0, 1)
                samples.append(
                    ProcessSample(
                        pid=int(info.get("pid") or 0),
                        name=str(info.get("name") or "unknown"),
                        cpu_percent=float(info.get("cpu_percent") or 0.0),
                        memory_mb=mem_mb,
                    )
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess) as exc:
                logger.debug("Skipping inaccessible process during health scan: %s", exc)

        top_procs = tuple(
            sorted(samples, key=lambda p: (p.cpu_percent, p.memory_mb), reverse=True)[:10]
        )
        return SystemMetricsSnapshot(
            cpu_percent=cpu,
            ram_percent=mem,
            disk_used_percent=disk.percent,
            disk_free_gb=round(disk.free / (1024**3), 2),
            battery_percent=float(battery.percent) if battery is not None else None,
            power_plugged=bool(battery.power_plugged) if battery is not None else None,
            processes=top_procs,
        )

    def evaluate(
        self,
        snapshot: SystemMetricsSnapshot,
        *,
        temp_dirs: Sequence[Path] = (),
    ) -> HealthReport:
        """Generate proactive health alerts and safe cleanup recommendations."""
        alerts: list[HealthAlert] = []
        suggestions: list[CleanupSuggestion] = []

        if snapshot.cpu_percent >= self.cpu_warn_pct:
            severity = (
                AlertSeverity.CRITICAL if snapshot.cpu_percent >= 95.0 else AlertSeverity.WARNING
            )
            alerts.append(
                HealthAlert(
                    code="HIGH_CPU",
                    severity=severity,
                    title="High CPU utilization",
                    detail=f"CPU usage is at {snapshot.cpu_percent:.1f}%.",
                )
            )

        if snapshot.ram_percent >= self.ram_warn_pct:
            severity = (
                AlertSeverity.CRITICAL if snapshot.ram_percent >= 95.0 else AlertSeverity.WARNING
            )
            alerts.append(
                HealthAlert(
                    code="HIGH_RAM",
                    severity=severity,
                    title="High memory usage",
                    detail=f"RAM utilization reached {snapshot.ram_percent:.1f}%.",
                )
            )

        if (
            snapshot.disk_used_percent >= self.disk_warn_pct
            or snapshot.disk_free_gb <= self.disk_min_free_gb
        ):
            severity = (
                AlertSeverity.CRITICAL
                if snapshot.disk_free_gb <= 5.0 or snapshot.disk_used_percent >= 95.0
                else AlertSeverity.WARNING
            )
            alerts.append(
                HealthAlert(
                    code="LOW_DISK",
                    severity=severity,
                    title="Low disk space",
                    detail=(
                        f"Disk is {snapshot.disk_used_percent:.1f}% full "
                        f"({snapshot.disk_free_gb:.1f} GB free)."
                    ),
                )
            )
            resolved_temps = tuple(Path(p).resolve() for p in temp_dirs if Path(p).exists())
            reclaim_mb = _dir_size_mb(resolved_temps) if resolved_temps else 0.0
            suggestions.append(
                CleanupSuggestion(
                    action_id="clean_temp_caches",
                    title="Clean temporary and build cache directories",
                    risk_tier="Ask First",
                    estimated_reclaim_mb=reclaim_mb,
                    target_paths=resolved_temps,
                )
            )

        if (
            snapshot.battery_percent is not None
            and snapshot.power_plugged is False
            and snapshot.battery_percent <= self.battery_low_pct
        ):
            severity = (
                AlertSeverity.CRITICAL
                if snapshot.battery_percent <= 10.0
                else AlertSeverity.WARNING
            )
            alerts.append(
                HealthAlert(
                    code="LOW_BATTERY",
                    severity=severity,
                    title="Low battery on DC power",
                    detail=f"Battery is at {snapshot.battery_percent:.0f}% and unplugged.",
                )
            )
            suggestions.append(
                CleanupSuggestion(
                    action_id="switch_power_saver",
                    title="Switch Windows power plan to Power Saver",
                    risk_tier="Direct",
                    estimated_reclaim_mb=0.0,
                )
            )

        for proc in snapshot.processes:
            if (
                proc.cpu_percent >= self.runaway_proc_cpu_pct
                or proc.memory_mb >= self.runaway_proc_ram_mb
            ):
                alerts.append(
                    HealthAlert(
                        code="RUNAWAY_PROCESS",
                        severity=AlertSeverity.WARNING,
                        title=f"High-resource process: {proc.name}",
                        detail=(
                            f"PID {proc.pid} using {proc.cpu_percent:.1f}% CPU "
                            f"and {proc.memory_mb:.0f} MB RAM."
                        ),
                    )
                )
                suggestions.append(
                    CleanupSuggestion(
                        action_id=f"inspect_process:{proc.pid}",
                        title=f"Review or throttle {proc.name} (PID {proc.pid})",
                        risk_tier="Ask First",
                        estimated_reclaim_mb=round(proc.memory_mb, 1),
                    )
                )

        return HealthReport(snapshot=snapshot, alerts=alerts, suggestions=suggestions)

    def execute_safe_cleanup(
        self,
        suggestion: CleanupSuggestion,
        *,
        allowed_roots: Sequence[str | Path],
        dry_run: bool = True,
    ) -> dict[str, int | float]:
        """Safely remove files in approved cache/temp directories with dry-run support."""
        roots = [Path(r).resolve() for r in allowed_roots]
        if not roots:
            raise ValueError("allowed_roots cannot be empty.")

        files_matched = 0
        bytes_reclaimed = 0
        for target in suggestion.target_paths:
            resolved = target.resolve()
            if not any(resolved.is_relative_to(root) for root in roots):
                raise PermissionError(f"Cleanup target outside approved roots: {resolved}")
            if not resolved.exists():
                continue
            for item in sorted(resolved.rglob("*")):
                if not item.is_file():
                    continue
                try:
                    size = item.stat().st_size
                    files_matched += 1
                    bytes_reclaimed += size
                    if not dry_run:
                        item.unlink(missing_ok=True)
                except OSError as exc:
                    logger.debug("Skipping locked cache file %s: %s", item, exc)

        return {
            "files_matched": files_matched,
            "reclaimed_mb": round(bytes_reclaimed / (1024 * 1024), 4),
            "executed": 0 if dry_run else 1,
        }
