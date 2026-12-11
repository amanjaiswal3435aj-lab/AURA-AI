"""Windows startup, diagnostics archive, and uninstall cleanup helpers."""

from __future__ import annotations

import json
import shutil
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

WINDOWS_RUN_KEY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"


@dataclass(frozen=True, slots=True)
class WindowsStartupSpec:
    """Declarative Windows startup-at-login and shortcut configuration."""

    app_name: str
    executable_path: Path
    arguments: tuple[str, ...] = ("--gui",)
    run_key_path: str = WINDOWS_RUN_KEY_PATH

    def command_line(self) -> str:
        exe_quoted = f'"{self.executable_path}"'
        if not self.arguments:
            return exe_quoted
        args_str = " ".join(self.arguments)
        return f"{exe_quoted} {args_str}"


def build_startup_reg_script(spec: WindowsStartupSpec, *, enable: bool = True) -> str:
    """Generate a deterministic PowerShell snippet for HKCU Run startup entry."""
    cmd = spec.command_line().replace('"', '`"')
    key = spec.run_key_path.replace('"', '`"')
    name = spec.app_name.replace('"', '`"')
    if enable:
        return (
            f'$path = "HKCU:\\{key}"\n'
            "if (-not (Test-Path $path)) { New-Item -Path $path -Force | Out-Null }\n"
            f'Set-ItemProperty -Path $path -Name "{name}" -Value "{cmd}"\n'
        )
    return (
        f'$path = "HKCU:\\{key}"\n'
        f'Remove-ItemProperty -Path $path -Name "{name}" -ErrorAction SilentlyContinue\n'
    )


def create_diagnostics_archive(
    *,
    log_files: tuple[Path, ...],
    output_dir: Path,
    app_version: str = "0.1.0",
) -> Path:
    """Create a zip archive of recent logs and diagnostic metadata for troubleshooting."""
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    archive_path = output_dir.resolve() / f"aura_diagnostics_{stamp}.zip"

    included: list[str] = []
    with zipfile.ZipFile(archive_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for lf in log_files:
            if lf.exists() and lf.is_file():
                zf.write(lf, arcname=f"logs/{lf.name}")
                included.append(lf.name)
        meta = {
            "app_name": "AURA AI",
            "version": app_version,
            "generated_at": datetime.now(UTC).isoformat(),
            "included_logs": included,
        }
        zf.writestr("diagnostics_manifest.json", json.dumps(meta, indent=2, sort_keys=True))

    return archive_path


def remove_paths_safely(targets: tuple[Path, ...]) -> tuple[Path, ...]:
    """Remove specified files or directories cleanly during uninstall or cleanup."""
    removed: list[Path] = []
    for target in targets:
        if not target.exists():
            continue
        if target.is_dir():
            shutil.rmtree(target)
            removed.append(target)
        elif target.is_file():
            target.unlink()
            removed.append(target)
    return tuple(removed)
