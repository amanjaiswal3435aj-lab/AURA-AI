"""Phase 19 Windows deployment, backup/restore, and recovery helpers for AURA AI."""

from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path


@dataclass(frozen=True, slots=True)
class DeploymentBundleSpec:
    """Declarative packaging and deployment specification for AURA AI on Windows."""

    app_name: str
    version: str
    cli_entrypoint: str
    gui_entrypoint: str
    install_root: Path
    data_dir: Path
    backup_dir: Path

    def required_directories(self) -> tuple[Path, ...]:
        return (self.install_root, self.data_dir, self.backup_dir)


def create_config_and_data_backup(
    *,
    source_files: tuple[Path, ...],
    backup_root: Path,
    label: str = "snapshot",
) -> Path:
    """Create a timestamped backup directory containing existing configuration/data files."""
    stamp = datetime.now(UTC).strftime("%Y%m%d_%H%M%S")
    safe_label = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in label)
    dest_dir = backup_root.resolve() / f"{stamp}_{safe_label}"
    dest_dir.mkdir(parents=True, exist_ok=True)

    manifest: list[str] = []
    for src in source_files:
        if src.exists() and src.is_file():
            target = dest_dir / src.name
            shutil.copy2(src, target)
            manifest.append(src.name)

    (dest_dir / "backup_manifest.json").write_text(
        json.dumps({"label": label, "files": manifest}, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return dest_dir


def restore_from_backup(
    *,
    backup_dir: Path,
    restore_root: Path,
) -> tuple[str, ...]:
    """Restore backed-up files listed in backup_manifest.json into restore_root."""
    manifest_path = backup_dir / "backup_manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Missing backup manifest in '{backup_dir}'.")

    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = data.get("files", [])
    restore_root.mkdir(parents=True, exist_ok=True)
    restored: list[str] = []

    for name in files:
        if not isinstance(name, str) or Path(name).name != name:
            continue
        src = backup_dir / name
        if src.exists() and src.is_file():
            dst = restore_root / name
            shutil.copy2(src, dst)
            restored.append(name)

    return tuple(restored)
