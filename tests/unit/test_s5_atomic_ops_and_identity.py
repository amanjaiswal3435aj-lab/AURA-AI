"""Section 5.3 tests: handle-backed identity, staged copy rollback, EXDEV move, ZIP rollback."""

from __future__ import annotations

import errno
import os
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from aura.tools import (
    CopyPathInput,
    CopyPathTool,
    ExtractArchiveInput,
    ExtractArchiveTool,
    MovePathInput,
    MovePathTool,
    PathSecurityError,
    ToolExecutionError,
    WindowsFileIdentity,
)


def _id(index: int) -> WindowsFileIdentity:
    return WindowsFileIdentity(volume_serial_number=101, file_index=index, file_attributes=0x20)


@pytest.mark.asyncio
async def test_s5_3_copy_new_dir_detects_identity_swap_and_cleans_stage_dir(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src_dir"
    dst = tmp_path / "dst_dir"
    src.mkdir()
    (src / "a.txt").write_text("alpha", encoding="utf-8")

    # Initial capture returns id(1), pre-commit recheck sees swapped id(2).
    identities = iter([_id(1), _id(2)])
    tool = CopyPathTool((tmp_path,))
    with patch(
        "aura.tools.file_management.get_windows_file_identity",
        side_effect=lambda _p: next(identities),
    ):
        with pytest.raises(PathSecurityError, match="changed identity"):
            await tool.execute(CopyPathInput(source_path=str(src), destination_path=str(dst)))

    assert not dst.exists()
    assert list(tmp_path.glob(".aura_copytree_*")) == []


@pytest.mark.asyncio
async def test_s5_3_copy_existing_dir_preserves_rollback_backups_on_incomplete_restore(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src_dir"
    dst = tmp_path / "dst_dir"
    src.mkdir()
    dst.mkdir()
    (src / "a.txt").write_text("NEW_A", encoding="utf-8")
    (src / "b.txt").write_text("NEW_B", encoding="utf-8")
    (dst / "a.txt").write_text("ORIG_A", encoding="utf-8")

    tool = CopyPathTool((tmp_path,))
    real_replace = os.replace

    def _fail_commit_and_restore(s: str | os.PathLike[str], d: str | os.PathLike[str]) -> None:
        if str(d).endswith("b.txt"):
            raise OSError("simulated failure on b.txt")
        if ".aura_copyrb_" in str(s) and str(d).endswith("a.txt"):
            raise PermissionError("simulated lock on restore")
        real_replace(s, d)

    with patch("os.replace", side_effect=_fail_commit_and_restore):
        with pytest.raises(ToolExecutionError, match="Recovery backups preserved"):
            await tool.execute(
                CopyPathInput(source_path=str(src), destination_path=str(dst), overwrite=True)
            )

    rb_dirs = list(tmp_path.glob(".aura_copyrb_*"))
    assert len(rb_dirs) == 1
    backups = list(rb_dirs[0].iterdir())
    assert len(backups) == 1
    assert backups[0].read_text(encoding="utf-8") == "ORIG_A"
    assert list(tmp_path.glob(".aura_copystage_*")) == []


@pytest.mark.asyncio
async def test_s5_3_move_directory_exdev_only_fallback_and_permission_error_rejection(
    tmp_path: Path,
) -> None:
    src = tmp_path / "folder_a"
    dst = tmp_path / "folder_b"
    src.mkdir()
    (src / "nested.txt").write_text("payload", encoding="utf-8")

    tool = MovePathTool((tmp_path,))

    # 1. PermissionError (non-EXDEV) must fail closed without copy/delete fallback.
    with patch("os.rename", side_effect=PermissionError(errno.EACCES, "access denied")):
        with pytest.raises(ToolExecutionError, match="Directory move failed"):
            await tool.execute(MovePathInput(source_path=str(src), destination_path=str(dst)))
    assert src.exists()
    assert not dst.exists()

    # 2. EXDEV triggers staged cross-volume directory copy + atomic rename + source cleanup.
    real_rename = os.rename
    fired_exdev = False

    def _exdev_on_source_only(s: str | os.PathLike[str], d: str | os.PathLike[str]) -> None:
        nonlocal fired_exdev
        if Path(s) == src and not fired_exdev:
            fired_exdev = True
            raise OSError(errno.EXDEV, "Cross-device link")
        real_rename(s, d)

    with patch("os.rename", side_effect=_exdev_on_source_only):
        out = await tool.execute(MovePathInput(source_path=str(src), destination_path=str(dst)))

    assert fired_exdev is True
    assert out.destination_path == str(dst)
    assert not src.exists()
    assert (dst / "nested.txt").read_text(encoding="utf-8") == "payload"
    assert list(tmp_path.glob(".aura_movedir_*")) == []


@pytest.mark.asyncio
async def test_s5_3_move_exdev_blocks_unlink_when_source_identity_changes(
    tmp_path: Path,
) -> None:
    src = tmp_path / "item.txt"
    dst = tmp_path / "moved.txt"
    src.write_text("hello", encoding="utf-8")

    real_replace = os.replace

    def _exdev_for_src(s: str | os.PathLike[str], d: str | os.PathLike[str]) -> None:
        if Path(s) == src:
            raise OSError(errno.EXDEV, "Cross-device link")
        real_replace(s, d)

    # Sequence: initial capture(1), pre-move check(1), pre-replace check(1), pre-unlink check(99).
    identities = iter([_id(1), _id(1), _id(1), _id(99)])
    tool = MovePathTool((tmp_path,))
    with (
        patch("os.replace", side_effect=_exdev_for_src),
        patch(
            "aura.tools.file_management.get_windows_file_identity",
            side_effect=lambda _p: next(identities),
        ),
    ):
        with pytest.raises(PathSecurityError, match="refusing to delete swapped path"):
            await tool.execute(MovePathInput(source_path=str(src), destination_path=str(dst)))

    # Swapped source must NOT be deleted.
    assert src.exists()
    assert (dst).read_text(encoding="utf-8") == "hello"


@pytest.mark.asyncio
async def test_s5_3_extract_archive_detects_identity_swap_and_preserves_zip_rollback_backups(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "pack.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("keep.txt", "NEW_KEEP")
        zf.writestr("second.txt", "NEW_SECOND")

    dest = tmp_path / "out_dir"
    dest.mkdir()
    (dest / "keep.txt").write_text("ORIG_KEEP", encoding="utf-8")

    tool = ExtractArchiveTool((tmp_path,))

    # 1. Identity swap between pre-check and ZipFile open fails closed without mutating dest.
    identities = iter([_id(10), _id(20)])
    with patch(
        "aura.tools.file_management.get_windows_file_identity",
        side_effect=lambda _p: next(identities),
    ):
        with pytest.raises(PathSecurityError, match="changed identity before extraction"):
            await tool.execute(
                ExtractArchiveInput(
                    archive_path=str(archive),
                    extract_to=str(dest),
                    overwrite=True,
                )
            )
    assert (dest / "keep.txt").read_text(encoding="utf-8") == "ORIG_KEEP"
    assert not (dest / "second.txt").exists()

    # 2. Mid-commit failure with clean rollback restores original and cleans up backup dir.
    real_replace = os.replace

    def _fail_second_only(s: str | os.PathLike[str], d: str | os.PathLike[str]) -> None:
        if str(d).endswith("second.txt"):
            raise OSError("simulated disk error on second.txt")
        real_replace(s, d)

    with patch("os.replace", side_effect=_fail_second_only):
        with pytest.raises(OSError, match="simulated disk error"):
            await tool.execute(
                ExtractArchiveInput(
                    archive_path=str(archive),
                    extract_to=str(dest),
                    overwrite=True,
                )
            )

    assert (dest / "keep.txt").read_text(encoding="utf-8") == "ORIG_KEEP"
    assert not (dest / "second.txt").exists()
    assert list(tmp_path.glob(".aura_zip_rb_*")) == []
