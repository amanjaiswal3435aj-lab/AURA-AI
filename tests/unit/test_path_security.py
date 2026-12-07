"""Security regression tests for S1.1 shared filesystem path-security boundary."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

from aura.agent import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools import (
    PathSecurityError,
    ReadTextFileInput,
    ReadTextFileTool,
    SearchFilesInput,
    SearchFilesTool,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
    get_windows_file_identity,
    is_path_within_approved_roots,
    is_reparse_point_or_symlink,
    iter_approved_files,
    resolve_approved_path,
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


def test_blocks_absolute_relative_traversal_ads_reserved_names_and_drive_relative(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()
    roots = (approved,)

    assert is_path_within_approved_roots(approved / "ok.txt", roots) is True
    assert is_path_within_approved_roots("nested/ok.txt", roots) is True

    invalid_candidates = [
        str(outside / "secret.txt"),
        str(approved / ".." / "outside" / "secret.txt"),
        "../outside/secret.txt",
        "sub/../../outside/secret.txt",
        str(approved / "note.txt:hidden_stream"),
        str(approved / "CON"),
        str(approved / "nul.txt"),
        str(approved / "COM1.log"),
        str(approved / "trailing_dot."),
        str(approved / "trailing_space "),
        "\\\\?\\C:\\Windows\\System32",
        "\\\\.\\PhysicalDrive0",
    ]
    if sys.platform == "win32":
        invalid_candidates.extend(["C:relative_escape.txt", "\\Windows\\System32"])

    for candidate in invalid_candidates:
        assert is_path_within_approved_roots(candidate, roots) is False, candidate
        with pytest.raises(PathSecurityError):
            resolve_approved_path(candidate, roots, must_exist=False)


def test_nested_approved_roots_select_deepest_root_and_preserve_isolation(
    tmp_path: Path,
) -> None:
    outer = tmp_path / "outer"
    inner = outer / "inner"
    inner.mkdir(parents=True)
    target = inner / "doc.md"
    target.write_text("hello", encoding="utf-8")

    resolved = resolve_approved_path(target, (outer, inner), must_exist=True)
    assert resolved == target.resolve()
    assert is_path_within_approved_roots(target, (outer, inner)) is True

    if sys.platform == "win32":
        identity = get_windows_file_identity(target)
        assert identity is not None
        assert identity.is_reparse_point is False
        assert identity.file_index != 0


@pytest.mark.skipif(sys.platform != "win32", reason="Windows directory junction test")
@pytest.mark.asyncio
async def test_windows_junction_blocked_by_policy_resolver_search_and_read(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()

    safe_file = approved / "safe_python.md"
    safe_file.write_text("python safe content", encoding="utf-8")
    secret_file = outside / "secret_python.md"
    secret_file.write_text("python secret outside", encoding="utf-8")

    junction = approved / "linked_outside"
    _create_windows_junction(junction, outside)

    try:
        assert is_reparse_point_or_symlink(junction) is True

        # 1. Shared boundary rejects direct, nested, and relative access through junction.
        assert is_path_within_approved_roots(junction, (approved,)) is False
        assert is_path_within_approved_roots(junction / "secret_python.md", (approved,)) is False
        assert (
            is_path_within_approved_roots("linked_outside/secret_python.md", (approved,)) is False
        )
        assert is_path_within_approved_roots(junction / "new_file.txt", (approved,)) is False

        with pytest.raises(PathSecurityError):
            resolve_approved_path(junction / "secret_python.md", (approved,), must_exist=True)

        # 2. PolicyEngine denies filesystem tools targeting the junction.
        engine = PolicyEngine(PolicyConfig(approved_directories=(approved,)))
        read_meta = ToolMetadata(
            name="read_text_file",
            description="Read file",
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
        )
        decision = engine.evaluate(read_meta, {"path": str(junction / "secret_python.md")})
        assert decision.decision is PolicyDecisionKind.DENY

        # 3. iter_approved_files and SearchFilesTool skip the junction completely.
        found_files = list(iter_approved_files(approved))
        assert found_files == [safe_file.resolve()]

        search_tool = SearchFilesTool((approved,))
        search_out = await search_tool.execute(SearchFilesInput(query="python"))
        assert [m.name for m in search_out.matches] == ["safe_python.md"]

        # 4. ReadTextFileTool refuses to read through the junction.
        read_tool = ReadTextFileTool((approved,))
        with pytest.raises(PathSecurityError):
            await read_tool.execute(ReadTextFileInput(path=str(junction / "secret_python.md")))

        # 5. Dangling junction (target deleted) is still detected and rejected.
        secret_file.unlink()
        outside.rmdir()
        assert is_reparse_point_or_symlink(junction) is True
        assert is_path_within_approved_roots(junction / "anything.txt", (approved,)) is False
    finally:
        if junction.exists() or is_reparse_point_or_symlink(junction):
            os.rmdir(junction)


def test_symlink_and_dangling_symlink_blocked_when_os_permits_creation(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()
    outside_file = outside / "secret.txt"
    outside_file.write_text("secret", encoding="utf-8")

    sym_file = approved / "sym_secret.txt"
    dangling = approved / "dangling.txt"
    try:
        os.symlink(outside_file, sym_file)
        os.symlink(outside / "missing.txt", dangling)
    except OSError, NotImplementedError:
        pytest.skip("OS policy does not allow unprivileged symlink creation.")

    assert is_reparse_point_or_symlink(sym_file) is True
    assert is_reparse_point_or_symlink(dangling) is True
    assert is_path_within_approved_roots(sym_file, (approved,)) is False
    assert is_path_within_approved_roots(dangling, (approved,)) is False
    with pytest.raises(PathSecurityError):
        resolve_approved_path(sym_file, (approved,), must_exist=True)
    with pytest.raises(PathSecurityError):
        resolve_approved_path(dangling, (approved,), must_exist=False)
