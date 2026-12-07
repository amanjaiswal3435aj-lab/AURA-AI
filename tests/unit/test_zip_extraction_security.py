"""Security and transactional rollback tests for S1.4-S1.5 ZIP extraction."""

import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from aura.tools import (
    ExtractArchiveInput,
    ExtractArchiveTool,
    PathSecurityError,
    ToolExecutionError,
    is_reparse_point_or_symlink,
)


def _create_windows_junction(link_path: Path, target_path: Path) -> None:
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"Could not create Windows junction: {result.stderr.strip()}")


@pytest.mark.asyncio
async def test_extract_archive_blocks_duplicates_case_collisions_conflicts_and_windows_hazards(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    approved.mkdir()
    tool = ExtractArchiveTool((approved,))

    # 1. Duplicate normalized path (sub/a.txt and sub//a.txt)
    dup_zip = approved / "dup.zip"
    with zipfile.ZipFile(dup_zip, "w") as zf:
        zf.writestr("sub/a.txt", "first")
        zf.writestr("sub//a.txt", "second")
    with pytest.raises(ToolExecutionError, match="duplicate|collid"):
        await tool.execute(
            ExtractArchiveInput(archive_path=str(dup_zip), extract_to=str(approved / "out_dup"))
        )
    assert not (approved / "out_dup").exists()

    # 2. Windows case-insensitive collision (Readme.txt vs README.TXT)
    case_zip = approved / "case.zip"
    with zipfile.ZipFile(case_zip, "w") as zf:
        zf.writestr("Readme.txt", "lower")
        zf.writestr("README.TXT", "upper")
    with pytest.raises(ToolExecutionError, match="case-colliding|duplicate"):
        await tool.execute(
            ExtractArchiveInput(archive_path=str(case_zip), extract_to=str(approved / "out_case"))
        )
    assert not (approved / "out_case").exists()

    # 3. File vs directory conflict inside archive (foo and foo/bar.txt)
    conflict_zip = approved / "conflict.zip"
    with zipfile.ZipFile(conflict_zip, "w") as zf:
        zf.writestr("foo", "i am a file")
        zf.writestr("foo/bar.txt", "nested under file")
    with pytest.raises(ToolExecutionError, match="conflict"):
        await tool.execute(
            ExtractArchiveInput(
                archive_path=str(conflict_zip),
                extract_to=str(approved / "out_conflict"),
            )
        )
    assert not (approved / "out_conflict").exists()

    # 4. Reserved Windows device names, ADS, invalid chars, trailing dots/spaces
    hazardous_names = [
        "CON",
        "sub/nul.txt",
        "COM1.log",
        "file.txt:hidden",
        "bad<name>.txt",
        "trailing_dot.",
        "trailing_space ",
        "C:/Windows/win.ini",
    ]
    for idx, bad_member in enumerate(hazardous_names):
        bad_zip = approved / f"bad_{idx}.zip"
        with zipfile.ZipFile(bad_zip, "w") as zf:
            zf.writestr(bad_member, "payload")
        out_dir = approved / f"out_bad_{idx}"
        with pytest.raises(PathSecurityError):
            await tool.execute(
                ExtractArchiveInput(archive_path=str(bad_zip), extract_to=str(out_dir))
            )
        assert not out_dir.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory junction test")
@pytest.mark.asyncio
async def test_extract_archive_blocks_junction_in_destination_or_nested_subdir(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()

    safe_zip = approved / "safe.zip"
    with zipfile.ZipFile(safe_zip, "w") as zf:
        zf.writestr("sub/inside.txt", "data")

    tool = ExtractArchiveTool((approved,))

    # 1. Extraction root itself is a junction.
    root_junction = approved / "j_root"
    _create_windows_junction(root_junction, outside)
    try:
        with pytest.raises(PathSecurityError):
            await tool.execute(
                ExtractArchiveInput(archive_path=str(safe_zip), extract_to=str(root_junction))
            )
        assert not any(outside.iterdir())
    finally:
        if root_junction.exists() or is_reparse_point_or_symlink(root_junction):
            os.rmdir(root_junction)

    # 2. Existing extraction root contains a nested junction matching archive subdir 'sub'.
    dest_dir = approved / "existing_dest"
    dest_dir.mkdir()
    nested_junction = dest_dir / "sub"
    _create_windows_junction(nested_junction, outside)
    try:
        with pytest.raises(PathSecurityError):
            await tool.execute(
                ExtractArchiveInput(archive_path=str(safe_zip), extract_to=str(dest_dir))
            )
        assert not any(outside.iterdir())
    finally:
        if nested_junction.exists() or is_reparse_point_or_symlink(nested_junction):
            os.rmdir(nested_junction)


@pytest.mark.asyncio
async def test_extract_archive_staging_leaves_no_partial_files_and_supports_root_and_rollback(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    approved.mkdir()

    # 1. Corrupted second entry fails in staging -> existing destination remains untouched.
    corrupt_zip = approved / "corrupt.zip"
    with zipfile.ZipFile(corrupt_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("good.txt", "should never be committed")
        zf.writestr("bad.txt", "corrupted payload data " * 50)

    # Flip bytes inside the second entry's compressed payload to trigger BadZipFile/zlib error.
    raw = bytearray(corrupt_zip.read_bytes())
    second_hdr = raw.find(b"PK\x03\x04", 4)
    assert second_hdr > 0
    payload_idx = second_hdr + 30 + len("bad.txt") + 2
    raw[payload_idx] ^= 0xFF
    corrupt_zip.write_bytes(bytes(raw))

    existing_dest = approved / "target"
    existing_dest.mkdir()
    orig = existing_dest / "good.txt"
    orig.write_text("original untouched content", encoding="utf-8")

    tool = ExtractArchiveTool((approved,))
    with pytest.raises(ToolExecutionError):
        await tool.execute(
            ExtractArchiveInput(
                archive_path=str(corrupt_zip),
                extract_to=str(existing_dest),
                overwrite=True,
            )
        )
    assert orig.read_text(encoding="utf-8") == "original untouched content"
    assert not (existing_dest / "bad.txt").exists()
    # Ensure no leftover temp staging directories remain.
    assert not any(p.name.startswith(".aura_zip_") for p in approved.iterdir())

    # 2. Safe extraction directly into approved root works cleanly with overwrite semantics.
    clean_zip = approved / "clean.zip"
    with zipfile.ZipFile(clean_zip, "w") as zf:
        zf.writestr("docs/hello.txt", "v1")

    res1 = await tool.execute(
        ExtractArchiveInput(archive_path=str(clean_zip), extract_to=str(approved))
    )
    assert res1.file_count == 1
    assert (approved / "docs" / "hello.txt").read_text(encoding="utf-8") == "v1"
    assert not any(p.name.startswith(".aura_zip_") for p in approved.iterdir())

    # overwrite=False rejects cleanly without touching v1.
    clean_zip_v2 = approved / "clean_v2.zip"
    with zipfile.ZipFile(clean_zip_v2, "w") as zf:
        zf.writestr("docs/hello.txt", "v2")

    with pytest.raises(ToolExecutionError, match="overwrite=False"):
        await tool.execute(
            ExtractArchiveInput(
                archive_path=str(clean_zip_v2),
                extract_to=str(approved),
                overwrite=False,
            )
        )
    assert (approved / "docs" / "hello.txt").read_text(encoding="utf-8") == "v1"

    # overwrite=True replaces atomically.
    res2 = await tool.execute(
        ExtractArchiveInput(
            archive_path=str(clean_zip_v2),
            extract_to=str(approved),
            overwrite=True,
        )
    )
    assert res2.file_count == 1
    assert (approved / "docs" / "hello.txt").read_text(encoding="utf-8") == "v2"
    assert not any(p.name.startswith(".aura_zip_") for p in approved.iterdir())
