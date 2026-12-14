"""Extended file tools: batch rename, duplicate/large-file scan, Recycle Bin, and safe delete."""

from __future__ import annotations

import asyncio
import ctypes
import fnmatch
import hashlib
import logging
import os
import re
import shutil
import uuid
from collections import defaultdict
from collections.abc import Iterable
from ctypes import wintypes
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

from pydantic import Field, model_validator

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import (
    assert_not_reparse_point,
    is_reparse_point_or_symlink,
    normalize_approved_roots,
    resolve_approved_path,
    validate_path_component,
)

_FO_DELETE = 3
_FOF_SILENT = 0x0004
_FOF_NOCONFIRMATION = 0x0010
_FOF_ALLOWUNDO = 0x0040
_FOF_NOERRORUI = 0x0400

_SKIP_SCAN_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__"})


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("wFunc", wintypes.UINT),
        ("pFrom", ctypes.c_void_p),
        ("pTo", ctypes.c_void_p),
        ("fFlags", wintypes.WORD),
        ("fAnyOperationsAborted", wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", wintypes.LPCWSTR),
    ]


@dataclass(frozen=True)
class PlannedRename:
    source: Path
    destination: Path


@runtime_checkable
class RecycleBinBackend(Protocol):
    """Injectable backend for moving a verified path to the OS Recycle Bin."""

    def send_to_recycle_bin(self, target: Path) -> None: ...


class WindowsRecycleBinBackend:
    """Native Windows Recycle Bin implementation via shell32.SHFileOperationW."""

    def send_to_recycle_bin(self, target: Path) -> None:
        if os.name != "nt":
            raise ToolExecutionError("Native Windows Recycle Bin is only supported on Windows.")
        shell32 = ctypes.windll.shell32
        shell32.SHFileOperationW.argtypes = [ctypes.POINTER(_SHFILEOPSTRUCTW)]
        shell32.SHFileOperationW.restype = ctypes.c_int

        # Double-null terminated UTF-16 path buffer required by SHFileOperationW
        path_buf = ctypes.create_unicode_buffer(f"{target}\0")
        op = _SHFILEOPSTRUCTW(
            hwnd=None,
            wFunc=_FO_DELETE,
            pFrom=ctypes.cast(path_buf, ctypes.c_void_p),
            pTo=None,
            fFlags=(_FOF_ALLOWUNDO | _FOF_NOCONFIRMATION | _FOF_NOERRORUI | _FOF_SILENT),
            fAnyOperationsAborted=False,
            hNameMappings=None,
            lpszProgressTitle=None,
        )
        rc = int(shell32.SHFileOperationW(ctypes.byref(op)))
        if rc != 0 or op.fAnyOperationsAborted:
            raise ToolExecutionError(
                f"Windows Recycle Bin operation failed for '{target}' (code={rc})."
            )
        if target.exists():
            raise ToolExecutionError(f"Path '{target}' still exists after Recycle Bin operation.")


def _is_approved_root_or_drive(target: Path, approved_dirs: tuple[Path, ...]) -> bool:
    resolved_target = target.resolve()
    if resolved_target.parent == resolved_target:
        return True
    roots = {r.resolve() for r in normalize_approved_roots(approved_dirs)}
    return resolved_target in roots


def _hash_file_chunks(path: Path, *, partial_only: bool = False) -> str:
    hasher = hashlib.sha256()
    chunk_size = 65536
    with path.open("rb") as fh:
        if partial_only:
            head = fh.read(chunk_size)
            hasher.update(head)
            size = path.stat().st_size
            if size > chunk_size:
                fh.seek(max(chunk_size, size - chunk_size))
                hasher.update(fh.read(chunk_size))
        else:
            while True:
                block = fh.read(chunk_size)
                if not block:
                    break
                hasher.update(block)
    return hasher.hexdigest()


def _plan_batch_renames(
    *,
    directory: Path,
    glob_pattern: str,
    find_text: str | None,
    replace_text: str,
    use_regex: bool,
    prefix: str,
    suffix: str,
    add_timestamp: bool,
    sequential: bool,
    start_index: int,
    pad_width: int,
    max_files: int,
) -> tuple[tuple[PlannedRename, ...], tuple[str, ...]]:
    regex_obj: re.Pattern[str] | None = None
    if find_text is not None and use_regex:
        try:
            regex_obj = re.compile(find_text)
        except re.error as exc:
            raise ToolExecutionError(f"Invalid regular expression '{find_text}': {exc}") from exc

    candidates: list[Path] = []
    with os.scandir(directory) as entries:
        for entry in sorted(entries, key=lambda e: e.name.lower()):
            if not entry.is_file(follow_symlinks=False):
                continue
            entry_path = Path(entry.path)
            if is_reparse_point_or_symlink(entry_path, fail_closed=True):
                continue
            if not fnmatch.fnmatch(entry.name, glob_pattern):
                continue
            candidates.append(entry_path)

    if len(candidates) > max_files:
        raise ToolExecutionError(
            f"Matched {len(candidates)} files, exceeding max_files={max_files}. "
            "Narrow glob_pattern or increase max_files."
        )

    planned: list[PlannedRename] = []
    conflicts: list[str] = []
    seen_targets: dict[str, Path] = {}
    existing_names = {p.name.lower(): p for p in directory.iterdir()}
    source_names = {p.name.lower() for p in candidates}

    seq_num = start_index
    for src in candidates:
        stem = src.stem
        ext = src.suffix

        new_stem = stem
        if find_text is not None:
            if regex_obj is not None:
                new_stem = regex_obj.sub(replace_text, new_stem)
            else:
                new_stem = new_stem.replace(find_text, replace_text)

        if add_timestamp:
            mtime = datetime.fromtimestamp(src.stat().st_mtime, tz=UTC).strftime("%Y%m%d")
            new_stem = f"{mtime}_{new_stem}" if new_stem else mtime

        if prefix:
            new_stem = f"{prefix}{new_stem}"
        if suffix:
            new_stem = f"{new_stem}{suffix}"

        if sequential:
            idx_str = str(seq_num).zfill(pad_width)
            new_stem = f"{new_stem}_{idx_str}" if new_stem else idx_str
            seq_num += 1

        new_name = f"{new_stem}{ext}"
        try:
            validate_path_component(new_name)
        except Exception as exc:
            conflicts.append(f"Invalid target name '{new_name}' for '{src.name}': {exc}")
            continue

        if new_name == src.name:
            continue

        dst = directory / new_name
        key = new_name.lower()
        if key in seen_targets:
            conflicts.append(
                f"Collision: both '{seen_targets[key].name}' and '{src.name}' map to '{new_name}'."
            )
            continue
        if key in existing_names and key not in source_names:
            conflicts.append(f"Collision: target '{new_name}' already exists in '{directory}'.")
            continue
        seen_targets[key] = src
        planned.append(PlannedRename(source=src, destination=dst))

    return tuple(planned), tuple(conflicts)


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class BatchRenameInput(StrictToolModel):
    """Parameters for previewing or applying a deterministic batch rename in one directory."""

    directory: str = Field(min_length=1, max_length=600)
    glob_pattern: str = Field(default="*", min_length=1, max_length=120)
    find_text: str | None = Field(default=None, min_length=1, max_length=200)
    replace_text: str = Field(default="", max_length=200)
    use_regex: bool = False
    prefix: str = Field(default="", max_length=80)
    suffix: str = Field(default="", max_length=80)
    add_timestamp: bool = False
    sequential: bool = False
    start_index: int = Field(default=1, ge=0, le=999999)
    pad_width: int = Field(default=3, ge=1, le=6)
    max_files: int = Field(default=200, ge=1, le=1000)

    @model_validator(mode="after")
    def require_transform(self) -> BatchRenameInput:
        has_op = any(
            (
                self.find_text is not None,
                bool(self.prefix),
                bool(self.suffix),
                self.add_timestamp,
                self.sequential,
            )
        )
        if not has_op:
            raise ValueError(
                "Specify at least one rename transform: find_text, prefix, suffix, "
                "add_timestamp=True, or sequential=True."
            )
        return self


class RenamePreviewItem(StrictToolModel):
    source_name: str
    new_name: str


class PreviewBatchRenameOutput(StrictToolModel):
    directory: str
    planned_count: int = Field(ge=0)
    conflict_count: int = Field(ge=0)
    renames: tuple[RenamePreviewItem, ...] = ()
    conflicts: tuple[str, ...] = ()


class ApplyBatchRenameOutput(StrictToolModel):
    directory: str
    renamed_count: int = Field(ge=0)
    renames: tuple[RenamePreviewItem, ...] = ()


class ScanDuplicateAndLargeFilesInput(StrictToolModel):
    """Scan an approved directory for exact SHA-256 duplicates and large files."""

    directory: str = Field(min_length=1, max_length=600)
    recursive: bool = True
    min_duplicate_bytes: int = Field(default=1024, ge=1, le=10**9)
    min_large_mb: float = Field(default=25.0, ge=0.1, le=100000.0)
    max_files_scanned: int = Field(default=5000, ge=1, le=25000)
    max_results: int = Field(default=25, ge=1, le=100)


class DuplicateGroupInfo(StrictToolModel):
    sha256: str
    size_bytes: int = Field(ge=0)
    reclaimable_bytes: int = Field(ge=0)
    files: tuple[str, ...]


class LargeFileInfo(StrictToolModel):
    path: str
    size_mb: float = Field(ge=0.0)
    modified_utc: str


class ScanDuplicateAndLargeFilesOutput(StrictToolModel):
    directory: str
    files_scanned: int = Field(ge=0)
    truncated: bool = False
    duplicate_groups: tuple[DuplicateGroupInfo, ...] = ()
    total_reclaimable_mb: float = Field(default=0.0, ge=0.0)
    large_files: tuple[LargeFileInfo, ...] = ()


class MoveToRecycleBinInput(StrictToolModel):
    """Safely move an approved file or subfolder to the Windows Recycle Bin."""

    target_path: str = Field(min_length=1, max_length=600)


class MoveToRecycleBinOutput(StrictToolModel):
    target_path: str
    was_directory: bool
    moved_to_recycle_bin: bool = True


class DeletePathPermanentlyInput(StrictToolModel):
    """Permanently delete an approved file or folder (gated under DESTRUCTIVE policy)."""

    target_path: str = Field(min_length=1, max_length=600)
    recursive: bool = False


class DeletePathPermanentlyOutput(StrictToolModel):
    target_path: str
    was_directory: bool
    deleted_permanently: bool = True


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class PreviewBatchRenameTool(BaseTool[BatchRenameInput, PreviewBatchRenameOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="preview_batch_rename",
            description=(
                "Preview a pattern, regex, prefix/suffix, timestamp, or sequential batch rename "
                "in an approved folder without modifying files."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[BatchRenameInput]:
        return BatchRenameInput

    @property
    def output_model(self) -> type[PreviewBatchRenameOutput]:
        return PreviewBatchRenameOutput

    def _run_sync(self, params: BatchRenameInput) -> PreviewBatchRenameOutput:
        directory = resolve_approved_path(params.directory, self._approved_dirs, must_exist=True)
        if not directory.is_dir():
            raise ToolExecutionError(f"Path '{directory}' is not a directory.")
        planned, conflicts = _plan_batch_renames(
            directory=directory,
            glob_pattern=params.glob_pattern,
            find_text=params.find_text,
            replace_text=params.replace_text,
            use_regex=params.use_regex,
            prefix=params.prefix,
            suffix=params.suffix,
            add_timestamp=params.add_timestamp,
            sequential=params.sequential,
            start_index=params.start_index,
            pad_width=params.pad_width,
            max_files=params.max_files,
        )
        return PreviewBatchRenameOutput(
            directory=str(directory),
            planned_count=len(planned),
            conflict_count=len(conflicts),
            renames=tuple(
                RenamePreviewItem(source_name=p.source.name, new_name=p.destination.name)
                for p in planned
            ),
            conflicts=conflicts,
        )

    async def execute(self, params: BatchRenameInput) -> PreviewBatchRenameOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ApplyBatchRenameTool(BaseTool[BatchRenameInput, ApplyBatchRenameOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="apply_batch_rename",
            description=(
                "Apply a pattern, regex, prefix/suffix, timestamp, or sequential batch rename "
                "in an approved folder with collision detection."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=25.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[BatchRenameInput]:
        return BatchRenameInput

    @property
    def output_model(self) -> type[ApplyBatchRenameOutput]:
        return ApplyBatchRenameOutput

    def _run_sync(self, params: BatchRenameInput) -> ApplyBatchRenameOutput:
        directory = resolve_approved_path(params.directory, self._approved_dirs, must_exist=True)
        if not directory.is_dir():
            raise ToolExecutionError(f"Path '{directory}' is not a directory.")
        planned, conflicts = _plan_batch_renames(
            directory=directory,
            glob_pattern=params.glob_pattern,
            find_text=params.find_text,
            replace_text=params.replace_text,
            use_regex=params.use_regex,
            prefix=params.prefix,
            suffix=params.suffix,
            add_timestamp=params.add_timestamp,
            sequential=params.sequential,
            start_index=params.start_index,
            pad_width=params.pad_width,
            max_files=params.max_files,
        )
        if conflicts:
            raise ToolExecutionError(
                "Batch rename aborted due to name conflict(s): " + "; ".join(conflicts[:5])
            )
        if not planned:
            return ApplyBatchRenameOutput(directory=str(directory), renamed_count=0, renames=())

        # Two-phase rename prevents mid-batch collisions when old/new name sets overlap
        token = uuid.uuid4().hex[:8]
        staged: list[tuple[Path, Path, Path]] = []
        try:
            for idx, item in enumerate(planned):
                tmp = directory / f".aura_rename_{token}_{idx}{item.source.suffix}"
                item.source.rename(tmp)
                staged.append((item.source, tmp, item.destination))
            for _, tmp, dst in staged:
                tmp.rename(dst)
        except OSError as exc:
            for orig, tmp, _ in reversed(staged):
                if tmp.exists() and not orig.exists():
                    try:
                        tmp.rename(orig)
                    except OSError:
                        logging.getLogger(__name__).debug(
                            "Suppressed non-fatal exception", exc_info=True
                        )
            raise ToolExecutionError(f"Batch rename failed and rolled back: {exc}") from exc

        return ApplyBatchRenameOutput(
            directory=str(directory),
            renamed_count=len(planned),
            renames=tuple(
                RenamePreviewItem(source_name=p.source.name, new_name=p.destination.name)
                for p in planned
            ),
        )

    async def execute(self, params: BatchRenameInput) -> ApplyBatchRenameOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ScanDuplicateAndLargeFilesTool(
    BaseTool[ScanDuplicateAndLargeFilesInput, ScanDuplicateAndLargeFilesOutput]
):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="scan_duplicate_and_large_files",
            description=(
                "Scan an approved folder for exact duplicate files (SHA-256) and large files "
                "to identify reclaimable disk space."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=45.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ScanDuplicateAndLargeFilesInput]:
        return ScanDuplicateAndLargeFilesInput

    @property
    def output_model(self) -> type[ScanDuplicateAndLargeFilesOutput]:
        return ScanDuplicateAndLargeFilesOutput

    def _run_sync(
        self,
        params: ScanDuplicateAndLargeFilesInput,
    ) -> ScanDuplicateAndLargeFilesOutput:
        root = resolve_approved_path(params.directory, self._approved_dirs, must_exist=True)
        if not root.is_dir():
            raise ToolExecutionError(f"Path '{root}' is not a directory.")

        by_size: dict[int, list[Path]] = defaultdict(list)
        large_candidates: list[tuple[int, float, Path]] = []
        min_large_bytes = int(params.min_large_mb * 1024 * 1024)
        scanned = 0
        truncated = False

        stack: list[Path] = [root]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for entry in entries:
                        entry_path = Path(entry.path)
                        if is_reparse_point_or_symlink(entry_path, fail_closed=True):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if params.recursive and entry.name not in _SKIP_SCAN_DIRS:
                                stack.append(entry_path)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        scanned += 1
                        if scanned > params.max_files_scanned:
                            truncated = True
                            stack.clear()
                            break
                        try:
                            st = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        size = int(st.st_size)
                        if size >= params.min_duplicate_bytes:
                            by_size[size].append(entry_path)
                        if size >= min_large_bytes:
                            large_candidates.append((size, float(st.st_mtime), entry_path))
            except OSError:
                continue

        dup_groups: list[DuplicateGroupInfo] = []
        total_reclaimable = 0

        for size, paths in by_size.items():
            if len(paths) < 2:
                continue
            by_partial: dict[str, list[Path]] = defaultdict(list)
            for p in paths:
                try:
                    by_partial[_hash_file_chunks(p, partial_only=True)].append(p)
                except OSError:
                    continue
            for partial_paths in by_partial.values():
                if len(partial_paths) < 2:
                    continue
                by_full: dict[str, list[Path]] = defaultdict(list)
                for p in partial_paths:
                    try:
                        by_full[_hash_file_chunks(p, partial_only=False)].append(p)
                    except OSError:
                        continue
                for digest, exact_paths in by_full.items():
                    if len(exact_paths) < 2:
                        continue
                    reclaim = size * (len(exact_paths) - 1)
                    total_reclaimable += reclaim
                    dup_groups.append(
                        DuplicateGroupInfo(
                            sha256=digest,
                            size_bytes=size,
                            reclaimable_bytes=reclaim,
                            files=tuple(sorted(str(p) for p in exact_paths)),
                        )
                    )

        dup_groups.sort(key=lambda g: g.reclaimable_bytes, reverse=True)
        large_candidates.sort(key=lambda item: item[0], reverse=True)

        large_out = tuple(
            LargeFileInfo(
                path=str(p),
                size_mb=round(sz / (1024 * 1024), 2),
                modified_utc=datetime.fromtimestamp(mtime, tz=UTC).isoformat(),
            )
            for sz, mtime, p in large_candidates[: params.max_results]
        )

        return ScanDuplicateAndLargeFilesOutput(
            directory=str(root),
            files_scanned=min(scanned, params.max_files_scanned),
            truncated=truncated,
            duplicate_groups=tuple(dup_groups[: params.max_results]),
            total_reclaimable_mb=round(total_reclaimable / (1024 * 1024), 2),
            large_files=large_out,
        )

    async def execute(
        self,
        params: ScanDuplicateAndLargeFilesInput,
    ) -> ScanDuplicateAndLargeFilesOutput:
        return await asyncio.to_thread(self._run_sync, params)


class MoveToRecycleBinTool(BaseTool[MoveToRecycleBinInput, MoveToRecycleBinOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        backend: RecycleBinBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._backend = backend
        self._metadata = ToolMetadata(
            name="move_to_recycle_bin",
            description=(
                "Safely move an approved file or subfolder to the Windows Recycle Bin "
                "(recoverable, refuses approved root folders)."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[MoveToRecycleBinInput]:
        return MoveToRecycleBinInput

    @property
    def output_model(self) -> type[MoveToRecycleBinOutput]:
        return MoveToRecycleBinOutput

    def _run_sync(self, params: MoveToRecycleBinInput) -> MoveToRecycleBinOutput:
        target = resolve_approved_path(params.target_path, self._approved_dirs, must_exist=True)
        assert_not_reparse_point(target, label="Target path")
        if _is_approved_root_or_drive(target, self._approved_dirs):
            raise ToolExecutionError(
                f"Refusing to move approved root directory '{target}' to the Recycle Bin."
            )
        was_dir = target.is_dir()
        self._backend.send_to_recycle_bin(target)
        return MoveToRecycleBinOutput(
            target_path=str(target),
            was_directory=was_dir,
            moved_to_recycle_bin=True,
        )

    async def execute(self, params: MoveToRecycleBinInput) -> MoveToRecycleBinOutput:
        return await asyncio.to_thread(self._run_sync, params)


class DeletePathPermanentlyTool(BaseTool[DeletePathPermanentlyInput, DeletePathPermanentlyOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="delete_path_permanently",
            description=(
                "Permanently delete an approved file or directory bypassing the Recycle Bin "
                "(DESTRUCTIVE policy tier)."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.DESTRUCTIVE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[DeletePathPermanentlyInput]:
        return DeletePathPermanentlyInput

    @property
    def output_model(self) -> type[DeletePathPermanentlyOutput]:
        return DeletePathPermanentlyOutput

    def _run_sync(self, params: DeletePathPermanentlyInput) -> DeletePathPermanentlyOutput:
        target = resolve_approved_path(params.target_path, self._approved_dirs, must_exist=True)
        assert_not_reparse_point(target, label="Target path")
        if _is_approved_root_or_drive(target, self._approved_dirs):
            raise ToolExecutionError(
                f"Refusing to permanently delete approved root directory '{target}'."
            )
        was_dir = target.is_dir()
        try:
            if was_dir:
                has_children = any(target.iterdir())
                if has_children and not params.recursive:
                    raise ToolExecutionError(
                        f"Directory '{target}' is not empty; pass recursive=True to delete it."
                    )
                shutil.rmtree(target)
            else:
                target.unlink()
        except ToolExecutionError:
            raise
        except OSError as exc:
            raise ToolExecutionError(f"Failed to permanently delete '{target}': {exc}") from exc

        return DeletePathPermanentlyOutput(
            target_path=str(target),
            was_directory=was_dir,
            deleted_permanently=True,
        )

    async def execute(self, params: DeletePathPermanentlyInput) -> DeletePathPermanentlyOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_extended_file_ops_tools(
    *,
    approved_directories: Iterable[Path],
    recycle_bin_backend: RecycleBinBackend | None = None,
) -> tuple[Tool, ...]:
    """Create batch rename, duplicate/large-file scanner, Recycle Bin, and safe delete tools."""
    backend = recycle_bin_backend or WindowsRecycleBinBackend()
    return (
        PreviewBatchRenameTool(approved_directories),
        ApplyBatchRenameTool(approved_directories),
        ScanDuplicateAndLargeFilesTool(approved_directories),
        MoveToRecycleBinTool(approved_directories, backend),
        DeletePathPermanentlyTool(approved_directories),
    )
