"""Unit tests for Phase 7 controlled file management and safe archive extraction."""

import stat
import zipfile
from pathlib import Path

import pytest

from aura.agent import (
    ApprovalDecision,
    ApprovalRequest,
    PolicyConfig,
    PolicyEngine,
    ToolExecutor,
)
from aura.tools import (
    ExtractArchiveInput,
    ExtractArchiveTool,
    ToolExecutionError,
    ToolExecutionStatus,
    ToolInvocationRequest,
    ToolRegistry,
    create_file_management_tools,
)


class _AlwaysApprove:
    async def request_approval(self, request: ApprovalRequest) -> ApprovalDecision:
        return ApprovalDecision(
            request_id=request.request_id,
            invocation_id=request.invocation_id,
            arguments_digest=request.arguments_digest,
            approved=True,
            decided_by="test_user",
        )


def _make_executor(approved_dir: Path) -> ToolExecutor:
    registry = ToolRegistry()
    for tool in create_file_management_tools((approved_dir,)):
        registry.register(tool)
    return ToolExecutor(
        registry,
        PolicyEngine(PolicyConfig(approved_directories=(approved_dir,))),
        require_audit_for_protected=False,
    )


@pytest.mark.asyncio
async def test_create_write_rename_copy_move_require_approval_and_stay_confined(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "workspace"
    outside = tmp_path / "outside"
    approved.mkdir()
    outside.mkdir()

    executor = _make_executor(approved)
    approver = _AlwaysApprove()

    # Mutating write without approval handler -> APPROVAL_REQUIRED (DenyAll default).
    blocked = await executor.execute(
        ToolInvocationRequest(
            tool_name="create_directory",
            arguments={"path": str(approved / "sub")},
        )
    )
    assert blocked.status is ToolExecutionStatus.APPROVAL_REQUIRED

    # Path outside approved root -> hard DENIED even before approval.
    denied = await executor.execute(
        ToolInvocationRequest(
            tool_name="write_text_file",
            arguments={"path": str(outside / "escape.txt"), "content": "nope"},
        ),
        approval_handler=approver,
    )
    assert denied.status is ToolExecutionStatus.DENIED

    # Create dir + write file + rename + copy + move with explicit approval.
    mk = await executor.execute(
        ToolInvocationRequest(
            tool_name="create_directory",
            arguments={"path": str(approved / "notes")},
        ),
        approval_handler=approver,
    )
    assert mk.status is ToolExecutionStatus.SUCCEEDED
    assert (approved / "notes").is_dir()

    wr = await executor.execute(
        ToolInvocationRequest(
            tool_name="write_text_file",
            arguments={
                "path": str(approved / "notes" / "draft.txt"),
                "content": "Hello AURA",
            },
        ),
        approval_handler=approver,
    )
    assert wr.status is ToolExecutionStatus.SUCCEEDED

    # Refuses silent overwrite by default.
    wr_dup = await executor.execute(
        ToolInvocationRequest(
            tool_name="write_text_file",
            arguments={
                "path": str(approved / "notes" / "draft.txt"),
                "content": "Overwrite attempt",
            },
        ),
        approval_handler=approver,
    )
    assert wr_dup.status is ToolExecutionStatus.FAILED

    rn = await executor.execute(
        ToolInvocationRequest(
            tool_name="rename_path",
            arguments={
                "path": str(approved / "notes" / "draft.txt"),
                "new_name": "final.txt",
            },
        ),
        approval_handler=approver,
    )
    assert rn.status is ToolExecutionStatus.SUCCEEDED
    assert (approved / "notes" / "final.txt").read_text(encoding="utf-8") == "Hello AURA"

    cp = await executor.execute(
        ToolInvocationRequest(
            tool_name="copy_path",
            arguments={
                "source_path": str(approved / "notes" / "final.txt"),
                "destination_path": str(approved / "backup" / "final_copy.txt"),
            },
        ),
        approval_handler=approver,
    )
    assert cp.status is ToolExecutionStatus.SUCCEEDED
    assert (approved / "backup" / "final_copy.txt").is_file()

    mv = await executor.execute(
        ToolInvocationRequest(
            tool_name="move_path",
            arguments={
                "source_path": str(approved / "backup" / "final_copy.txt"),
                "destination_path": str(approved / "archived" / "moved.txt"),
            },
        ),
        approval_handler=approver,
    )
    assert mv.status is ToolExecutionStatus.SUCCEEDED
    assert not (approved / "backup" / "final_copy.txt").exists()
    assert (approved / "archived" / "moved.txt").is_file()

    # Moving to an outside path is hard-denied by PolicyEngine.
    mv_escape = await executor.execute(
        ToolInvocationRequest(
            tool_name="move_path",
            arguments={
                "source_path": str(approved / "archived" / "moved.txt"),
                "destination_path": str(outside / "stolen.txt"),
            },
        ),
        approval_handler=approver,
    )
    assert mv_escape.status is ToolExecutionStatus.DENIED


@pytest.mark.asyncio
async def test_organize_folder_preview_is_read_only_and_apply_moves_safely(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "downloads"
    approved.mkdir()
    (approved / "notes.md").write_text("# Notes", encoding="utf-8")
    (approved / "script.py").write_text("print(1)", encoding="utf-8")
    (approved / "photo.png").write_bytes(b"PNG")
    (approved / ".hidden").write_text("skip", encoding="utf-8")

    executor = _make_executor(approved)

    # Preview auto-approves (READ_ONLY) and does not mutate disk.
    preview = await executor.execute(
        ToolInvocationRequest(
            tool_name="preview_organize_folder",
            arguments={"directory": str(approved)},
        )
    )
    assert preview.status is ToolExecutionStatus.SUCCEEDED
    assert preview.output is not None
    assert preview.output["total_planned"] == 3
    assert (approved / "notes.md").exists()

    # Apply requires explicit approval.
    apply_blocked = await executor.execute(
        ToolInvocationRequest(
            tool_name="apply_organize_folder",
            arguments={"directory": str(approved)},
        )
    )
    assert apply_blocked.status is ToolExecutionStatus.APPROVAL_REQUIRED

    applied = await executor.execute(
        ToolInvocationRequest(
            tool_name="apply_organize_folder",
            arguments={"directory": str(approved)},
        ),
        approval_handler=_AlwaysApprove(),
    )
    assert applied.status is ToolExecutionStatus.SUCCEEDED
    assert applied.output is not None
    assert applied.output["total_moved"] == 3
    assert (approved / "documents" / "notes.md").is_file()
    assert (approved / "code" / "script.py").is_file()
    assert (approved / "images" / "photo.png").is_file()
    assert (approved / ".hidden").is_file()


@pytest.mark.asyncio
async def test_create_project_structure_scaffolds_cleanly_and_blocks_traversal(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "projects"
    approved.mkdir()
    executor = _make_executor(approved)
    approver = _AlwaysApprove()

    created = await executor.execute(
        ToolInvocationRequest(
            tool_name="create_project_structure",
            arguments={
                "root_dir": str(approved),
                "project_name": "demo-app",
                "template": "python_package",
                "extra_directories": ["configs"],
            },
        ),
        approval_handler=approver,
    )
    assert created.status is ToolExecutionStatus.SUCCEEDED
    proj = approved / "demo-app"
    assert (proj / "src" / "demo_app" / "__init__.py").is_file()
    assert (proj / "tests" / "__init__.py").is_file()
    assert (proj / "configs").is_dir()

    bad = await executor.execute(
        ToolInvocationRequest(
            tool_name="create_project_structure",
            arguments={
                "root_dir": str(approved),
                "project_name": "bad-app",
                "extra_directories": ["../../escape"],
            },
        ),
        approval_handler=approver,
    )
    assert bad.status is ToolExecutionStatus.FAILED


@pytest.mark.asyncio
async def test_extract_archive_succeeds_on_safe_zip_and_blocks_zip_slip_symlinks_and_bombs(
    tmp_path: Path,
) -> None:
    approved = tmp_path / "archives"
    approved.mkdir()

    safe_zip = approved / "safe.zip"
    with zipfile.ZipFile(safe_zip, "w") as zf:
        zf.writestr("hello.txt", "Safe content")
        zf.writestr("sub/nested.md", "# Nested")

    executor = _make_executor(approved)
    approver = _AlwaysApprove()

    ok = await executor.execute(
        ToolInvocationRequest(
            tool_name="extract_archive",
            arguments={
                "archive_path": str(safe_zip),
                "extract_to": str(approved / "out_safe"),
            },
        ),
        approval_handler=approver,
    )
    assert ok.status is ToolExecutionStatus.SUCCEEDED
    assert (approved / "out_safe" / "hello.txt").read_text(encoding="utf-8") == "Safe content"
    assert (approved / "out_safe" / "sub" / "nested.md").is_file()

    # Zip Slip archive must be rejected with zero files written outside.
    slip_zip = approved / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("../escaped.txt", "pwned")

    slip_res = await executor.execute(
        ToolInvocationRequest(
            tool_name="extract_archive",
            arguments={
                "archive_path": str(slip_zip),
                "extract_to": str(approved / "out_slip"),
            },
        ),
        approval_handler=approver,
    )
    assert slip_res.status is ToolExecutionStatus.FAILED
    assert not (approved / "escaped.txt").exists()

    # Symlink entry inside zip must be rejected.
    sym_zip = approved / "sym.zip"
    with zipfile.ZipFile(sym_zip, "w") as zf:
        info = zipfile.ZipInfo("link.txt")
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "C:/Windows/System32")

    sym_res = await executor.execute(
        ToolInvocationRequest(
            tool_name="extract_archive",
            arguments={
                "archive_path": str(sym_zip),
                "extract_to": str(approved / "out_sym"),
            },
        ),
        approval_handler=approver,
    )
    assert sym_res.status is ToolExecutionStatus.FAILED

    # Size-capped extraction blocks oversized archives cleanly.
    big_zip = approved / "big.zip"
    with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big.txt", "A" * 10000)

    small_cap_tool = ExtractArchiveTool((approved,), max_total_bytes=2048)
    with pytest.raises(ToolExecutionError, match="exceeds limit"):
        await small_cap_tool.execute(
            ExtractArchiveInput(
                archive_path=str(big_zip),
                extract_to=str(approved / "out_big"),
            )
        )
