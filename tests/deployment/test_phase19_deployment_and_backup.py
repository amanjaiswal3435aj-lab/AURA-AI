"""Phase 19 deployment specification, backup/restore, and Windows ops tests."""

from __future__ import annotations

import zipfile
from pathlib import Path

from aura.deployment import (
    DeploymentBundleSpec,
    WindowsStartupSpec,
    build_startup_reg_script,
    create_config_and_data_backup,
    create_diagnostics_archive,
    remove_paths_safely,
    restore_from_backup,
)


def test_bundle_spec_and_backup_restore_roundtrip(tmp_path: Path) -> None:
    cfg = tmp_path / "settings.json"
    db = tmp_path / "aura.db"
    cfg.write_text('{"mode": "local"}', encoding="utf-8")
    db.write_bytes(b"SQLite-test-bytes")

    spec = DeploymentBundleSpec(
        app_name="AURA AI",
        version="0.1.0",
        cli_entrypoint="aura",
        gui_entrypoint="aura-gui",
        install_root=tmp_path / "install",
        data_dir=tmp_path / "data",
        backup_dir=tmp_path / "backups",
    )
    assert len(spec.required_directories()) == 3

    snap_dir = create_config_and_data_backup(
        source_files=(cfg, db),
        backup_root=spec.backup_dir,
        label="pre_update",
    )
    assert (snap_dir / "backup_manifest.json").exists()

    restore_target = tmp_path / "restored"
    restored = restore_from_backup(backup_dir=snap_dir, restore_root=restore_target)
    assert set(restored) == {"settings.json", "aura.db"}
    assert (restore_target / "settings.json").read_text(encoding="utf-8") == '{"mode": "local"}'
    assert (restore_target / "aura.db").read_bytes() == b"SQLite-test-bytes"


def test_startup_script_diagnostics_archive_and_cleanup(tmp_path: Path) -> None:
    startup = WindowsStartupSpec(
        app_name="AURA AI",
        executable_path=tmp_path / "aura-gui.exe",
    )
    enable_script = build_startup_reg_script(startup, enable=True)
    disable_script = build_startup_reg_script(startup, enable=False)
    assert "Set-ItemProperty" in enable_script
    assert "Remove-ItemProperty" in disable_script

    log_file = tmp_path / "aura.log"
    log_file.write_text("2026-12-11 INFO AURA started\n", encoding="utf-8")
    archive = create_diagnostics_archive(
        log_files=(log_file,),
        output_dir=tmp_path / "diag",
    )
    assert archive.exists()
    with zipfile.ZipFile(archive, mode="r") as zf:
        assert "logs/aura.log" in zf.namelist()
        assert "diagnostics_manifest.json" in zf.namelist()

    scratch_dir = tmp_path / "scratch_dir"
    scratch_dir.mkdir()
    (scratch_dir / "temp.txt").write_text("temp", encoding="utf-8")
    removed = remove_paths_safely((log_file, scratch_dir))
    assert log_file in removed
    assert scratch_dir in removed
    assert not log_file.exists()
    assert not scratch_dir.exists()
