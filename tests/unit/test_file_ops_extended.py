"""Unit tests for file_ops_extended: batch rename, duplicate/large scan, Recycle Bin, delete."""

from __future__ import annotations

from pathlib import Path

import pytest

from aura.agent.policy import PolicyConfig, PolicyDecisionKind, PolicyEngine
from aura.tools.exceptions import ToolExecutionError
from aura.tools.file_ops_extended import create_extended_file_ops_tools


class FakeRecycleBinBackend:
    def __init__(self) -> None:
        self.recycled: list[Path] = []

    def send_to_recycle_bin(self, target: Path) -> None:
        self.recycled.append(target)
        if target.is_dir():
            for child in sorted(target.rglob("*"), reverse=True):
                if child.is_file():
                    child.unlink()
                else:
                    child.rmdir()
            target.rmdir()
        else:
            target.unlink()


@pytest.mark.asyncio
async def test_batch_rename_preview_apply_and_collision_guard(tmp_path: Path) -> None:
    folder = tmp_path / "photos"
    folder.mkdir()
    (folder / "img_1.txt").write_text("a", encoding="utf-8")
    (folder / "img_2.txt").write_text("b", encoding="utf-8")

    tools = {
        t.metadata.name: t
        for t in create_extended_file_ops_tools(
            approved_directories=(tmp_path,),
            recycle_bin_backend=FakeRecycleBinBackend(),
        )
    }
    assert len(tools) == 5

    preview = await tools["preview_batch_rename"].execute(
        tools["preview_batch_rename"].input_model(
            directory=str(folder),
            glob_pattern="img_*.txt",
            find_text="img_",
            replace_text="shot_",
            sequential=True,
            pad_width=2,
        )
    )
    assert preview.planned_count == 2
    assert preview.conflict_count == 0
    assert [r.new_name for r in preview.renames] == ["shot_1_01.txt", "shot_2_02.txt"]
    assert (folder / "img_1.txt").exists()  # dry run did not touch disk

    applied = await tools["apply_batch_rename"].execute(
        tools["apply_batch_rename"].input_model(
            directory=str(folder),
            glob_pattern="img_*.txt",
            find_text="img_",
            replace_text="shot_",
            sequential=True,
            pad_width=2,
        )
    )
    assert applied.renamed_count == 2
    assert (folder / "shot_1_01.txt").exists()
    assert (folder / "shot_2_02.txt").exists()

    # Regex mapping two files to the same name triggers conflict abort
    with pytest.raises(ToolExecutionError, match="conflict"):
        await tools["apply_batch_rename"].execute(
            tools["apply_batch_rename"].input_model(
                directory=str(folder),
                find_text=r".*",
                replace_text="same",
                use_regex=True,
            )
        )


@pytest.mark.asyncio
async def test_duplicate_and_large_file_scanner(tmp_path: Path) -> None:
    payload = b"AURA-DUP-" * 500  # ~4.5 KB
    (tmp_path / "dup_a.bin").write_bytes(payload)
    sub = tmp_path / "nested"
    sub.mkdir()
    (sub / "dup_b.bin").write_bytes(payload)
    (tmp_path / "unique.bin").write_bytes(b"X" * 2000)
    (tmp_path / "big.bin").write_bytes(b"Z" * (250 * 1024))  # ~0.24 MB

    tools = {
        t.metadata.name: t
        for t in create_extended_file_ops_tools(
            approved_directories=(tmp_path,),
            recycle_bin_backend=FakeRecycleBinBackend(),
        )
    }

    res = await tools["scan_duplicate_and_large_files"].execute(
        tools["scan_duplicate_and_large_files"].input_model(
            directory=str(tmp_path),
            min_duplicate_bytes=100,
            min_large_mb=0.2,
        )
    )
    assert res.files_scanned == 4
    assert len(res.duplicate_groups) == 1
    assert len(res.duplicate_groups[0].files) == 2
    assert res.duplicate_groups[0].reclaimable_bytes == len(payload)
    assert len(res.large_files) == 1
    assert res.large_files[0].path.endswith("big.bin")


@pytest.mark.asyncio
async def test_recycle_bin_permanent_delete_and_policy_tiers(tmp_path: Path) -> None:
    backend = FakeRecycleBinBackend()
    tools = {
        t.metadata.name: t
        for t in create_extended_file_ops_tools(
            approved_directories=(tmp_path,),
            recycle_bin_backend=backend,
        )
    }

    f1 = tmp_path / "temp.log"
    f1.write_text("log", encoding="utf-8")
    rec_out = await tools["move_to_recycle_bin"].execute(
        tools["move_to_recycle_bin"].input_model(target_path=str(f1))
    )
    assert rec_out.moved_to_recycle_bin is True
    assert backend.recycled == [f1.resolve()]
    assert not f1.exists()

    # Refuses recycling or deleting approved root itself
    with pytest.raises(ToolExecutionError, match="approved root"):
        await tools["move_to_recycle_bin"].execute(
            tools["move_to_recycle_bin"].input_model(target_path=str(tmp_path))
        )

    # Non-empty dir requires recursive=True for permanent delete
    non_empty = tmp_path / "dir_del"
    non_empty.mkdir()
    (non_empty / "child.txt").write_text("x", encoding="utf-8")
    with pytest.raises(ToolExecutionError, match="recursive=True"):
        await tools["delete_path_permanently"].execute(
            tools["delete_path_permanently"].input_model(target_path=str(non_empty))
        )

    del_out = await tools["delete_path_permanently"].execute(
        tools["delete_path_permanently"].input_model(target_path=str(non_empty), recursive=True)
    )
    assert del_out.deleted_permanently is True and not non_empty.exists()

    # Policy tiers: READ_ONLY allowed, LOCAL_WRITE approval, DESTRUCTIVE denied by default
    strict = PolicyEngine(
        PolicyConfig(
            approved_directories=(tmp_path,),
            allow_destructive_with_approval=False,
        )
    )
    assert (
        strict.evaluate(
            tools["scan_duplicate_and_large_files"].metadata,
            {"directory": str(tmp_path)},
        ).decision
        is PolicyDecisionKind.ALLOW
    )
    assert (
        strict.evaluate(
            tools["move_to_recycle_bin"].metadata,
            {"target_path": str(tmp_path / "x.txt")},
        ).decision
        is PolicyDecisionKind.REQUIRE_APPROVAL
    )
    assert (
        strict.evaluate(
            tools["delete_path_permanently"].metadata,
            {"target_path": str(tmp_path / "x.txt")},
        ).decision
        is PolicyDecisionKind.DENY
    )
