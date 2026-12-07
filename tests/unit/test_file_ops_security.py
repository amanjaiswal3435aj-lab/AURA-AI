"""Security and integrity tests for S1.2-S1.3 derived paths and file operations."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from aura.tools import (
    ApplyOrganizeFolderTool,
    CaptureScreenshotInput,
    CaptureScreenshotTool,
    CopyPathInput,
    CopyPathTool,
    CreateDirectoryInput,
    CreateDirectoryTool,
    CreateProjectStructureInput,
    CreateProjectStructureTool,
    MovePathInput,
    MovePathTool,
    OrganizeFolderInput,
    PathSecurityError,
    PreviewOrganizeFolderTool,
    RenamePathInput,
    RenamePathTool,
    ToolExecutionError,
    WriteTextFileInput,
    WriteTextFileTool,
    encode_rgba_to_png,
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


class _FakeScreenshotBackend:
    def read_clipboard(self) -> str:
        return ""

    def write_clipboard(self, text: str) -> None:
        return None

    def send_keyboard_shortcut(self, keys: tuple[str, ...]) -> None:
        return None

    def get_screen_size(self) -> tuple[int, int]:
        return (100, 100)

    def perform_mouse_action(self, **kwargs) -> None:
        return None

    def capture_screenshot(self, *, region) -> tuple[bytes, int, int]:
        return encode_rgba_to_png(2, 2, b"\x00\x00\x00\xff" * 4), 2, 2

    def send_notification(self, **kwargs) -> bool:
        return True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory junction tests")
@pytest.mark.asyncio
async def test_derived_destination_junctions_blocked_across_file_and_screenshot_tools(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()

    src_file = approved / "note.md"
    src_file.write_text("hello", encoding="utf-8")

    # 1. Organize folder with a junction at 'documents' must fail closed in preview AND apply.
    docs_junction = approved / "documents"
    _create_windows_junction(docs_junction, outside)
    try:
        preview_tool = PreviewOrganizeFolderTool((approved,))
        apply_tool = ApplyOrganizeFolderTool((approved,))
        with pytest.raises(PathSecurityError):
            await preview_tool.execute(OrganizeFolderInput(directory=str(approved)))
        with pytest.raises(PathSecurityError):
            await apply_tool.execute(OrganizeFolderInput(directory=str(approved)))
        assert src_file.exists()
        assert not (outside / "note.md").exists()
    finally:
        if docs_junction.exists() or is_reparse_point_or_symlink(docs_junction):
            os.rmdir(docs_junction)

    # 2. Copy/Move/Write/Screenshot into a junction destination must fail closed.
    dest_junction = approved / "redirect_dir"
    _create_windows_junction(dest_junction, outside)
    try:
        copy_tool = CopyPathTool((approved,))
        move_tool = MovePathTool((approved,))
        write_tool = WriteTextFileTool((approved,))
        shot_tool = CaptureScreenshotTool((approved,), backend=_FakeScreenshotBackend())

        with pytest.raises(PathSecurityError):
            await copy_tool.execute(
                CopyPathInput(source_path=str(src_file), destination_path=str(dest_junction))
            )
        with pytest.raises(PathSecurityError):
            await move_tool.execute(
                MovePathInput(source_path=str(src_file), destination_path=str(dest_junction))
            )
        with pytest.raises(PathSecurityError):
            await write_tool.execute(
                WriteTextFileInput(path=str(dest_junction / "escape.txt"), content="nope")
            )
        with pytest.raises(PathSecurityError):
            await shot_tool.execute(
                CaptureScreenshotInput(output_path=str(dest_junction / "escape.png"))
            )
        assert not any(outside.iterdir())
    finally:
        if dest_junction.exists() or is_reparse_point_or_symlink(dest_junction):
            os.rmdir(dest_junction)

    # 3. Directory copy containing an internal junction fails cleanly with zero partial output.
    src_tree = approved / "src_tree"
    src_tree.mkdir()
    (src_tree / "legit.txt").write_text("ok", encoding="utf-8")
    inner_junction = src_tree / "sneaky"
    _create_windows_junction(inner_junction, outside)
    dest_tree = approved / "dest_tree"
    try:
        copy_tool = CopyPathTool((approved,))
        with pytest.raises(PathSecurityError):
            await copy_tool.execute(
                CopyPathInput(source_path=str(src_tree), destination_path=str(dest_tree))
            )
        assert not dest_tree.exists()
    finally:
        if inner_junction.exists() or is_reparse_point_or_symlink(inner_junction):
            os.rmdir(inner_junction)

    # 4. Project structure refuses pre-existing junction at a derived subdir before writing files.
    proj_dir = approved / "myproj"
    proj_dir.mkdir()
    proj_docs_junction = proj_dir / "docs"
    _create_windows_junction(proj_docs_junction, outside)
    try:
        proj_tool = CreateProjectStructureTool((approved,))
        with pytest.raises(PathSecurityError):
            await proj_tool.execute(
                CreateProjectStructureInput(
                    root_dir=str(approved),
                    project_name="myproj",
                    template="python_package",
                )
            )
        assert not (proj_dir / "README.md").exists()
    finally:
        if proj_docs_junction.exists() or is_reparse_point_or_symlink(proj_docs_junction):
            os.rmdir(proj_docs_junction)


@pytest.mark.asyncio
async def test_file_vs_dir_conflicts_reserved_names_and_case_handling(tmp_path: Path) -> None:
    approved = tmp_path / "approved"
    approved.mkdir()

    file_a = approved / "alpha.txt"
    file_a.write_text("alpha", encoding="utf-8")
    file_b = approved / "beta.txt"
    file_b.write_text("beta", encoding="utf-8")
    subdir = approved / "folder"
    subdir.mkdir()

    rename_tool = RenamePathTool((approved,))
    copy_tool = CopyPathTool((approved,))
    move_tool = MovePathTool((approved,))
    mkdir_tool = CreateDirectoryTool((approved,))
    shot_tool = CaptureScreenshotTool((approved,), backend=_FakeScreenshotBackend())

    # Reserved Windows names, ADS, and trailing dots/spaces rejected in rename & project tools.
    for bad_name in ("CON", "nul.txt", "evil:stream", "trailing.", "padded "):
        with pytest.raises(ToolExecutionError):
            await rename_tool.execute(RenamePathInput(path=str(file_a), new_name=bad_name))

    # Case-only rename on Windows succeeds cleanly; colliding with distinct file fails.
    if sys.platform == "win32":
        renamed = await rename_tool.execute(
            RenamePathInput(path=str(file_a), new_name="Alpha.txt", overwrite=False)
        )
        assert Path(renamed.new_path).name == "Alpha.txt"
        file_a = approved / "Alpha.txt"

        with pytest.raises(ToolExecutionError, match="already exists"):
            await rename_tool.execute(
                RenamePathInput(path=str(file_a), new_name="BETA.TXT", overwrite=False)
            )
        # Copy/move onto self (including case-variant) is rejected.
        with pytest.raises(ToolExecutionError, match="differ"):
            await copy_tool.execute(
                CopyPathInput(
                    source_path=str(file_a),
                    destination_path=str(approved / "alpha.txt"),
                )
            )

    # File-vs-directory conflicts rejected across tools.
    with pytest.raises(ToolExecutionError):
        await copy_tool.execute(
            CopyPathInput(source_path=str(subdir), destination_path=str(file_b), overwrite=True)
        )
    with pytest.raises(ToolExecutionError):
        await move_tool.execute(
            MovePathInput(source_path=str(subdir), destination_path=str(file_b), overwrite=True)
        )
    with pytest.raises(ToolExecutionError):
        await mkdir_tool.execute(CreateDirectoryInput(path=str(file_b)))

    png_dir = approved / "dir.png"
    png_dir.mkdir()
    with pytest.raises(ToolExecutionError):
        await shot_tool.execute(CaptureScreenshotInput(output_path=str(png_dir), overwrite=True))
