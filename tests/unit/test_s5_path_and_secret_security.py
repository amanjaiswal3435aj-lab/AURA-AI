"""Section 5.1, 5.2, and 5.4 tests: approved dirs, reparse fail-closed, and secret blocking."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from aura.tools import (
    PathSecurityError,
    ReadTextFileInput,
    ReadTextFileTool,
    SearchFilesInput,
    SearchFilesTool,
    ToolExecutionError,
    WriteTextFileInput,
    WriteTextFileTool,
    assert_not_secret_file,
    is_secret_file_path,
)
from aura.tools.path_security import (
    ReparseInspectionStatus,
    assert_not_reparse_point,
    is_path_within_approved_roots,
    resolve_approved_path,
)
from aura.tools.ripgrep_search import run_ripgrep_search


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
async def test_s5_1_approved_dir_enforcement_fails_closed_outside_roots_and_mixed_prefixes(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    sibling = tmp_path / "approved_evil"
    approved.mkdir()
    sibling.mkdir()
    secret_outside = sibling / "leak.txt"
    secret_outside.write_text("outside", encoding="utf-8")

    # Empty approved roots must fail closed for read, write, search, and predicate.
    assert is_path_within_approved_roots(secret_outside, ()) is False
    with pytest.raises(PathSecurityError):
        await ReadTextFileTool(()).execute(ReadTextFileInput(path=str(secret_outside)))
    with pytest.raises(PathSecurityError):
        await WriteTextFileTool(()).execute(
            WriteTextFileInput(path=str(approved / "x.txt"), content="nope")
        )
    with pytest.raises(ToolExecutionError):
        await SearchFilesTool(()).execute(SearchFilesInput(query="outside"))

    # Sibling prefix, traversal, ADS, and mixed-slash device prefixes all fail closed.
    read_tool = ReadTextFileTool((approved,))
    write_tool = WriteTextFileTool((approved,))
    search_tool = SearchFilesTool((approved,))

    note_str = str(approved / "note.txt")
    for bad_path in (
        str(secret_outside),
        str(approved / ".." / "approved_evil" / "leak.txt"),
        str(approved / "note.txt:hidden"),
        r"\\?/" + note_str,
        "//." + "\\" + note_str,
    ):
        assert is_path_within_approved_roots(bad_path, (approved,)) is False
        with pytest.raises(PathSecurityError):
            resolve_approved_path(bad_path, (approved,), must_exist=False)
        with pytest.raises(PathSecurityError):
            await read_tool.execute(ReadTextFileInput(path=bad_path))
        with pytest.raises(PathSecurityError):
            await write_tool.execute(WriteTextFileInput(path=bad_path, content="nope"))

    with pytest.raises(PathSecurityError):
        await search_tool.execute(SearchFilesInput(query="outside", directory=str(sibling)))


@pytest.mark.asyncio
async def test_s5_2_reparse_inspection_status_fails_closed_on_junction_and_inspection_error(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()
    target_file = approved / "normal.txt"
    target_file.write_text("ok", encoding="utf-8")

    # Fail closed whenever ReparseInspectionStatus reports INSPECTION_FAILED.
    with patch(
        "aura.tools.path_security.inspect_reparse_point",
        return_value=ReparseInspectionStatus.INSPECTION_FAILED,
    ):
        with pytest.raises(PathSecurityError, match="fail-closed"):
            assert_not_reparse_point(target_file)
        with pytest.raises(PathSecurityError):
            resolve_approved_path(str(target_file), (approved,), must_exist=True)

    # Real Windows directory junction escape attempt is blocked for read & search.
    if sys.platform == "win32":
        (outside / "secret_note.txt").write_text("needle_token", encoding="utf-8")
        junction = approved / "escape_link"
        _create_windows_junction(junction, outside)
        try:
            read_tool = ReadTextFileTool((approved,))
            search_tool = SearchFilesTool((approved,))
            with pytest.raises(PathSecurityError):
                await read_tool.execute(ReadTextFileInput(path=str(junction / "secret_note.txt")))
            out = await search_tool.execute(SearchFilesInput(query="needle_token"))
            assert out.matches == ()
        finally:
            if junction.exists():
                os.rmdir(junction)


@pytest.mark.parametrize(
    "rel_path",
    [
        ".env",
        ".env.local",
        ".env.production",
        "id_rsa",
        "id_ed25519",
        "server.pem",
        "private.key",
        "cert.p12",
        "cert.pfx",
        "passwords.kdbx",
        "credentials.json",
        "secrets.yaml",
        ".netrc",
        ".npmrc",
        ".pypirc",
        ".aws/credentials",
        ".ssh/config",
        ".ssh/id_rsa",
    ],
)
def test_s5_4_is_secret_file_path_matches_all_sensitive_classes(
    tmp_path: Path, rel_path: str
) -> None:
    p = tmp_path / rel_path
    assert is_secret_file_path(p) is True
    with pytest.raises(PathSecurityError):
        assert_not_secret_file(p)


def test_s5_4_public_ssh_keys_and_regular_code_files_remain_allowed(tmp_path: Path) -> None:
    for rel_path in ("notes.md", "src/app.py", "README.txt", ".ssh/id_ed25519.pub"):
        assert is_secret_file_path(tmp_path / rel_path) is False


@pytest.mark.asyncio
async def test_s5_4_read_and_search_tools_block_env_keys_and_credentials(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    approved.mkdir()
    (approved / ".aws").mkdir()
    (approved / ".ssh").mkdir()

    token = "ULTRA_SECRET_MARKER_9911"
    secret_files = [
        approved / ".env",
        approved / ".env.local",
        approved / "id_rsa",
        approved / "tls.pem",
        approved / "credentials.json",
        approved / ".aws" / "credentials",
        approved / ".ssh" / "id_ed25519",
    ]
    for sf in secret_files:
        sf.write_text(f"API_KEY={token}\n", encoding="utf-8")

    safe_file = approved / "readme.md"
    safe_file.write_text(f"Public guide mentions {token}\n", encoding="utf-8")

    read_tool = ReadTextFileTool((approved,))
    for sf in secret_files:
        with pytest.raises(PathSecurityError, match="secret-file protection"):
            await read_tool.execute(ReadTextFileInput(path=str(sf)))

    ok_read = await read_tool.execute(ReadTextFileInput(path=str(safe_file)))
    assert token in ok_read.content

    # Pure-Python search must only return safe_file and never leak secret files.
    search_tool = SearchFilesTool((approved,))
    res_content = await search_tool.execute(SearchFilesInput(query=token))
    assert [Path(m.path).name for m in res_content.matches] == ["readme.md"]

    res_name = await search_tool.execute(SearchFilesInput(query=".env"))
    assert res_name.matches == ()

    res_cred = await search_tool.execute(SearchFilesInput(query="credentials"))
    assert res_cred.matches == ()


@pytest.mark.asyncio
async def test_s5_4_ripgrep_fast_path_blocks_secrets_outside_paths_and_returns_valid_output(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "approved"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()

    safe = approved / "guide.md"
    env_file = approved / ".env"
    escaped = outside / "leak.md"
    safe.write_text("needle in guide\n", encoding="utf-8")
    env_file.write_text("needle in env\n", encoding="utf-8")
    escaped.write_text("needle outside\n", encoding="utf-8")

    ndjson = "\n".join(
        json.dumps(
            {
                "type": "match",
                "data": {
                    "path": {"text": str(p)},
                    "line_number": 1,
                    "lines": {"text": "needle line\n"},
                },
            }
        )
        for p in (env_file, escaped, safe)
    )
    completed = subprocess.CompletedProcess(args=["rg"], returncode=0, stdout=ndjson, stderr="")

    # 1. run_ripgrep_search excludes .env via post-filter AND passes --no-follow + globs.
    with patch("aura.tools.ripgrep_search.subprocess.run", return_value=completed) as run_mock:
        rg_hits = run_ripgrep_search((approved,), query="needle", rg_executable="rg")
    assert rg_hits is not None
    assert all(h.path.name != ".env" for h in rg_hits)
    cmd_args = run_mock.call_args.args[0]
    assert "--no-follow" in cmd_args
    assert "!.env" in cmd_args

    # 2. SearchFilesTool ripgrep branch drops .env and outside-root hits and validates cleanly.
    search_tool = SearchFilesTool((approved,))
    search_tool._policy_engine = SimpleNamespace(
        config=SimpleNamespace(approved_directories=(approved,))
    )
    with patch("aura.tools.ripgrep_search.subprocess.run", return_value=completed):
        with patch("aura.tools.ripgrep_search.find_ripgrep_executable", return_value="rg"):
            out = await search_tool.execute(SearchFilesInput(query="needle"))

    assert [Path(m.path).name for m in out.matches] == ["guide.md"]
    assert out.matches[0].matched_in == "content"
    assert out.scanned_files == 1
