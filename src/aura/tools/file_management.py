"""Controlled Windows file management tools strictly confined to approved roots."""

import asyncio
import errno
import logging
import os
import shutil
import stat
import tempfile
import zipfile
import zlib
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import Field

from aura.tools.base import BaseTool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import (
    PathSecurityError,
    get_windows_file_identity,
    is_reparse_point_or_symlink,
    normalize_approved_roots,
    resolve_approved_path,
    validate_path_component,
)

logger = logging.getLogger(__name__)

_EXTENSION_CATEGORIES: dict[str, str] = {
    ".txt": "documents",
    ".md": "documents",
    ".markdown": "documents",
    ".pdf": "documents",
    ".doc": "documents",
    ".docx": "documents",
    ".rtf": "documents",
    ".py": "code",
    ".js": "code",
    ".ts": "code",
    ".html": "code",
    ".css": "code",
    ".c": "code",
    ".cpp": "code",
    ".java": "code",
    ".ps1": "code",
    ".json": "data",
    ".yaml": "data",
    ".yml": "data",
    ".toml": "data",
    ".csv": "data",
    ".xml": "data",
    ".sql": "data",
    ".png": "images",
    ".jpg": "images",
    ".jpeg": "images",
    ".gif": "images",
    ".webp": "images",
    ".svg": "images",
    ".bmp": "images",
    ".mp3": "audio",
    ".wav": "audio",
    ".flac": "audio",
    ".ogg": "audio",
    ".mp4": "video",
    ".mkv": "video",
    ".mov": "video",
    ".avi": "video",
    ".zip": "archives",
    ".tar": "archives",
    ".gz": "archives",
    ".7z": "archives",
}

_INVALID_NAME_CHARS = frozenset('<>:"/\\|?*')


def _normalize_roots(approved_directories: Sequence[Path]) -> tuple[Path, ...]:
    return normalize_approved_roots(approved_directories)


def _resolve_approved_path(
    raw_path: str,
    roots: tuple[Path, ...],
    *,
    must_exist: bool,
) -> Path:
    """Resolve a file or directory path strictly inside approved_directories."""
    return resolve_approved_path(raw_path, roots, must_exist=must_exist)


def _is_cross_device_error(exc: OSError) -> bool:
    """Return True only when an OSError represents a cross-volume/cross-device move."""
    return exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17


def _same_filesystem_entry(path_a: Path, path_b: Path) -> bool:
    """Return whether two existing paths refer to the same underlying filesystem entry."""
    id_a = get_windows_file_identity(path_a)
    id_b = get_windows_file_identity(path_b)
    if id_a is not None and id_b is not None:
        return (
            id_a.volume_serial_number == id_b.volume_serial_number
            and id_a.file_index == id_b.file_index
        )
    try:
        return os.path.samefile(path_a, path_b)
    except OSError:
        return False


def _ensure_not_reparse(path: Path, *, label: str = "Path") -> None:
    """Raise PathSecurityError if path is a symlink, junction, or reparse point."""
    if is_reparse_point_or_symlink(path):
        raise PathSecurityError(f"{label} '{path}' is a symbolic link, junction, or reparse point.")


def _revalidate_derived_path(
    path: Path,
    roots: tuple[Path, ...],
    *,
    must_exist: bool,
) -> Path:
    """Revalidate a derived path against approved roots and reparse-point rules."""
    resolved = resolve_approved_path(str(path), roots, must_exist=must_exist)
    _ensure_not_reparse(resolved)
    return resolved


def _atomic_write_bytes(
    target: Path,
    data: bytes,
    roots: tuple[Path, ...],
    *,
    overwrite: bool,
    create_parents: bool = False,
) -> bool:
    """Write bytes via temp file + atomic replace with pre-write revalidation."""
    validated = _revalidate_derived_path(target, roots, must_exist=False)
    existed = validated.exists()
    if existed:
        if validated.is_dir():
            raise ToolExecutionError(f"Path '{validated}' is a directory.")
        if not overwrite:
            raise ToolExecutionError(f"File '{validated}' already exists and overwrite=False.")

    parent = validated.parent
    if not parent.exists():
        if not create_parents:
            raise ToolExecutionError(f"Parent directory '{parent}' does not exist.")
        parent.mkdir(parents=True, exist_ok=True)
    _revalidate_derived_path(parent, roots, must_exist=True)

    fd, tmp_name = tempfile.mkstemp(prefix=".aura_tmp_", dir=str(parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
        _revalidate_derived_path(validated, roots, must_exist=False)
        if validated.exists():
            if validated.is_dir():
                raise ToolExecutionError(f"Path '{validated}' is a directory.")
            if not overwrite:
                raise ToolExecutionError(
                    f"File '{validated}' appeared before write and overwrite=False."
                )
        os.replace(tmp_path, validated)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return existed


def _scan_directory_tree_safely(
    source: Path,
    *,
    max_files: int,
    max_total_bytes: int,
) -> tuple[list[Path], list[tuple[Path, int]], int]:
    """Collect relative directories and files without following symlinks or junctions."""
    rel_dirs: list[Path] = []
    rel_files: list[tuple[Path, int]] = []
    total_bytes = 0

    stack: list[Path] = [source]
    while stack:
        current = stack.pop()
        _ensure_not_reparse(current, label="Source directory")
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: (e.name.lower(), e.name))
        except OSError as exc:
            raise ToolExecutionError(f"Failed to scan directory '{current}': {exc}") from exc

        child_dirs: list[Path] = []
        for entry in entries:
            entry_path = Path(entry.path)
            if is_reparse_point_or_symlink(entry_path):
                raise PathSecurityError(
                    f"Refusing to traverse symbolic link, junction, or reparse point "
                    f"'{entry.name}'."
                )
            rel = entry_path.relative_to(source)
            if entry.is_dir(follow_symlinks=False):
                rel_dirs.append(rel)
                child_dirs.append(entry_path)
            elif entry.is_file(follow_symlinks=False):
                size = entry.stat(follow_symlinks=False).st_size
                total_bytes += size
                rel_files.append((rel, size))
                if len(rel_files) > max_files:
                    raise ToolExecutionError(
                        f"Directory copy exceeds max file count ({max_files})."
                    )
                if total_bytes > max_total_bytes:
                    raise ToolExecutionError(
                        f"Directory copy exceeds max byte limit ({max_total_bytes} bytes)."
                    )
        stack.extend(reversed(child_dirs))

    return rel_dirs, rel_files, total_bytes


def _validate_single_name(name: str, *, field_label: str) -> str:
    """Validate a single filename or folder name with no separators or Windows hazards."""
    if not name or not name.strip():
        raise ToolExecutionError(f"{field_label} must be a valid name.")
    if name != name.strip():
        raise PathSecurityError(f"{field_label} must not have leading or trailing whitespace.")
    if name in {".", ".."}:
        raise ToolExecutionError(f"{field_label} must be a valid name.")
    if any(ch in _INVALID_NAME_CHARS for ch in name):
        raise ToolExecutionError(f"{field_label} '{name}' contains invalid path characters.")
    if Path(name).name != name:
        raise ToolExecutionError(f"{field_label} '{name}' must not contain directory separators.")
    return validate_path_component(name)


def _categorize_filename(path: Path) -> str:
    return _EXTENSION_CATEGORIES.get(path.suffix.lower(), "other")


class CreateDirectoryInput(StrictToolModel):
    """Input model for creating a directory inside approved roots."""

    path: str = Field(min_length=1, max_length=600)
    parents: bool = True
    exist_ok: bool = True


class CreateDirectoryOutput(StrictToolModel):
    """Result of creating a directory."""

    path: str
    created: bool
    already_existed: bool


class CreateDirectoryTool(BaseTool[CreateDirectoryInput, CreateDirectoryOutput]):
    """Create a new folder strictly inside approved directories."""

    def __init__(self, approved_directories: Sequence[Path] = ()) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._metadata = ToolMetadata(
            name="create_directory",
            description="Create a directory inside approved directories.",
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CreateDirectoryInput]:
        return CreateDirectoryInput

    @property
    def output_model(self) -> type[CreateDirectoryOutput]:
        return CreateDirectoryOutput

    def _run_sync(self, params: CreateDirectoryInput) -> CreateDirectoryOutput:
        target = _resolve_approved_path(params.path, self._roots, must_exist=False)
        _ensure_not_reparse(target, label="Directory")
        if target.exists():
            if not target.is_dir():
                raise ToolExecutionError(f"Path '{target}' already exists as a file.")
            if not params.exist_ok:
                raise ToolExecutionError(f"Directory '{target}' already exists.")
            return CreateDirectoryOutput(
                path=str(target),
                created=False,
                already_existed=True,
            )

        if not params.parents and not target.parent.exists():
            raise ToolExecutionError(f"Parent directory '{target.parent}' does not exist.")
        _revalidate_derived_path(target, self._roots, must_exist=False)
        target.mkdir(parents=params.parents, exist_ok=params.exist_ok)
        return CreateDirectoryOutput(
            path=str(target),
            created=True,
            already_existed=False,
        )

    async def execute(self, params: CreateDirectoryInput) -> CreateDirectoryOutput:
        return await asyncio.to_thread(self._run_sync, params)


class WriteTextFileInput(StrictToolModel):
    """Input model for creating or writing a UTF-8 text file."""

    path: str = Field(min_length=1, max_length=600)
    content: str = Field(default="", max_length=256 * 1024)
    overwrite: bool = False
    create_parents: bool = False


class WriteTextFileOutput(StrictToolModel):
    """Result of writing a UTF-8 text file."""

    path: str
    bytes_written: int = Field(ge=0)
    overwritten: bool


class WriteTextFileTool(BaseTool[WriteTextFileInput, WriteTextFileOutput]):
    """Write a bounded UTF-8 text file inside approved directories."""

    def __init__(self, approved_directories: Sequence[Path] = ()) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._metadata = ToolMetadata(
            name="write_text_file",
            description=("Create or overwrite a UTF-8 text file inside approved directories."),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[WriteTextFileInput]:
        return WriteTextFileInput

    @property
    def output_model(self) -> type[WriteTextFileOutput]:
        return WriteTextFileOutput

    def _run_sync(self, params: WriteTextFileInput) -> WriteTextFileOutput:
        target = _resolve_approved_path(params.path, self._roots, must_exist=False)
        encoded = params.content.encode("utf-8")
        overwritten = _atomic_write_bytes(
            target,
            encoded,
            self._roots,
            overwrite=params.overwrite,
            create_parents=params.create_parents,
        )
        return WriteTextFileOutput(
            path=str(target),
            bytes_written=len(encoded),
            overwritten=overwritten,
        )

    async def execute(self, params: WriteTextFileInput) -> WriteTextFileOutput:
        return await asyncio.to_thread(self._run_sync, params)


class RenamePathInput(StrictToolModel):
    """Input model for renaming a file or directory within its parent folder."""

    path: str = Field(min_length=1, max_length=600)
    new_name: str = Field(min_length=1, max_length=255)
    overwrite: bool = False


class RenamePathOutput(StrictToolModel):
    """Result of renaming a file or folder."""

    old_path: str
    new_path: str


class RenamePathTool(BaseTool[RenamePathInput, RenamePathOutput]):
    """Rename a file or directory inside its existing approved parent directory."""

    def __init__(self, approved_directories: Sequence[Path] = ()) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._metadata = ToolMetadata(
            name="rename_path",
            description="Rename a file or folder inside an approved directory.",
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[RenamePathInput]:
        return RenamePathInput

    @property
    def output_model(self) -> type[RenamePathOutput]:
        return RenamePathOutput

    def _run_sync(self, params: RenamePathInput) -> RenamePathOutput:
        source = _resolve_approved_path(params.path, self._roots, must_exist=True)
        if source in self._roots:
            raise ToolExecutionError("Cannot rename a configured approved root folder.")
        _ensure_not_reparse(source, label="Source path")
        source_id = get_windows_file_identity(source)
        source_is_dir = source.is_dir()

        clean_name = _validate_single_name(params.new_name, field_label="new_name")
        derived_dest = source.parent / clean_name
        _revalidate_derived_path(derived_dest, self._roots, must_exist=False)

        same_entry = derived_dest.exists() and _same_filesystem_entry(source, derived_dest)
        if same_entry:
            if source.name == clean_name:
                raise ToolExecutionError("Target name is identical to the current name.")
        elif derived_dest.exists():
            if derived_dest.is_dir():
                raise ToolExecutionError(f"Cannot overwrite existing directory '{derived_dest}'.")
            if source_is_dir:
                raise ToolExecutionError(
                    f"Cannot rename directory '{source}' over existing file '{derived_dest}'."
                )
            if not params.overwrite:
                raise ToolExecutionError(
                    f"Target '{derived_dest}' already exists and overwrite=False."
                )

        # Revalidate source identity and derived destination immediately before rename.
        if not source.exists():
            raise ToolExecutionError(f"Source '{source}' disappeared before rename.")
        _ensure_not_reparse(source, label="Source path")
        if source_id is not None and get_windows_file_identity(source) != source_id:
            raise PathSecurityError(f"Source '{source}' changed identity before rename.")
        _revalidate_derived_path(derived_dest, self._roots, must_exist=False)

        if same_entry or not derived_dest.exists():
            os.rename(source, derived_dest)
        else:
            os.replace(source, derived_dest)
        return RenamePathOutput(old_path=str(source), new_path=str(derived_dest))

    async def execute(self, params: RenamePathInput) -> RenamePathOutput:
        return await asyncio.to_thread(self._run_sync, params)


class CopyPathInput(StrictToolModel):
    """Input model for copying a file or folder between approved paths."""

    source_path: str = Field(min_length=1, max_length=600)
    destination_path: str = Field(min_length=1, max_length=600)
    overwrite: bool = False


class CopyPathOutput(StrictToolModel):
    """Result of copying a file or directory."""

    source_path: str
    destination_path: str
    is_directory: bool
    files_copied: int = Field(ge=0)
    bytes_copied: int = Field(ge=0)


class CopyPathTool(BaseTool[CopyPathInput, CopyPathOutput]):
    """Copy a file or bounded directory tree strictly inside approved directories."""

    def __init__(
        self,
        approved_directories: Sequence[Path] = (),
        *,
        max_files: int = 200,
        max_total_bytes: int = 50 * 1024 * 1024,
    ) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._max_files = max(1, max_files)
        self._max_total_bytes = max(1024, max_total_bytes)
        self._metadata = ToolMetadata(
            name="copy_path",
            description="Copy a file or bounded directory inside approved directories.",
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CopyPathInput]:
        return CopyPathInput

    @property
    def output_model(self) -> type[CopyPathOutput]:
        return CopyPathOutput

    def _copy_single_file_atomic(
        self,
        source: Path,
        dest: Path,
        *,
        overwrite: bool,
    ) -> None:
        _revalidate_derived_path(dest, self._roots, must_exist=False)
        dest.parent.mkdir(parents=True, exist_ok=True)
        _revalidate_derived_path(dest.parent, self._roots, must_exist=True)

        fd, tmp_name = tempfile.mkstemp(prefix=".aura_copy_", dir=str(dest.parent))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            shutil.copy2(source, tmp_path)
            _revalidate_derived_path(dest, self._roots, must_exist=False)
            if dest.exists():
                if dest.is_dir():
                    raise ToolExecutionError(f"Cannot overwrite existing directory '{dest}'.")
                if not overwrite:
                    raise ToolExecutionError(
                        f"Destination '{dest}' already exists and overwrite=False."
                    )
            os.replace(tmp_path, dest)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def _run_sync(self, params: CopyPathInput) -> CopyPathOutput:
        source = _resolve_approved_path(params.source_path, self._roots, must_exist=True)
        dest = _resolve_approved_path(params.destination_path, self._roots, must_exist=False)
        _ensure_not_reparse(source, label="Source path")
        _ensure_not_reparse(dest, label="Destination path")
        source_id = get_windows_file_identity(source)

        if source == dest or (dest.exists() and _same_filesystem_entry(source, dest)):
            raise ToolExecutionError("source_path and destination_path must differ.")

        if source.is_file():
            if dest.exists() and dest.is_dir():
                dest = _revalidate_derived_path(
                    dest / source.name,
                    self._roots,
                    must_exist=False,
                )
            if dest.exists() and _same_filesystem_entry(source, dest):
                raise ToolExecutionError("source_path and destination_path refer to the same file.")
            if dest.exists():
                if dest.is_dir():
                    raise ToolExecutionError(
                        f"Cannot copy file '{source.name}' over existing directory '{dest}'."
                    )
                if not params.overwrite:
                    raise ToolExecutionError(
                        f"Destination '{dest}' already exists and overwrite=False."
                    )
            size = source.stat().st_size
            if size > self._max_total_bytes:
                raise ToolExecutionError(
                    f"File '{source.name}' exceeds max copy limit ({self._max_total_bytes} bytes)."
                )
            if source_id is not None and get_windows_file_identity(source) != source_id:
                raise PathSecurityError(f"Source '{source}' changed identity before copy.")
            self._copy_single_file_atomic(source, dest, overwrite=params.overwrite)
            return CopyPathOutput(
                source_path=str(source),
                destination_path=str(dest),
                is_directory=False,
                files_copied=1,
                bytes_copied=size,
            )

        if dest.is_relative_to(source):
            raise ToolExecutionError("Cannot copy a directory into itself.")
        if dest.exists():
            if not dest.is_dir():
                raise ToolExecutionError(
                    f"Cannot copy directory '{source}' over existing file '{dest}'."
                )
            if not params.overwrite:
                raise ToolExecutionError(
                    f"Destination directory '{dest}' already exists and overwrite=False."
                )

        rel_dirs, rel_files, total_bytes = _scan_directory_tree_safely(
            source,
            max_files=self._max_files,
            max_total_bytes=self._max_total_bytes,
        )

        if not dest.exists():
            dest.parent.mkdir(parents=True, exist_ok=True)
            _revalidate_derived_path(dest.parent, self._roots, must_exist=True)
            stage_dir = Path(tempfile.mkdtemp(prefix=".aura_copytree_", dir=str(dest.parent)))
            try:
                for rel_dir in rel_dirs:
                    (stage_dir / rel_dir).mkdir(parents=True, exist_ok=True)
                for rel_file, expected_size in rel_files:
                    src_file = source / rel_file
                    _ensure_not_reparse(src_file, label="Source file")
                    dst_file = stage_dir / rel_file
                    dst_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_file, dst_file)
                    if dst_file.stat().st_size != expected_size:
                        raise ToolExecutionError(
                            f"Staged copy verification failed for '{rel_file}'."
                        )
                if source_id is not None and get_windows_file_identity(source) != source_id:
                    raise PathSecurityError(f"Source '{source}' changed identity during copy.")
                _revalidate_derived_path(dest, self._roots, must_exist=False)
                if dest.exists():
                    raise ToolExecutionError(f"Destination '{dest}' appeared during copy.")
                os.rename(stage_dir, dest)
            except Exception:
                shutil.rmtree(stage_dir, ignore_errors=True)
                raise
        else:
            # Pre-validate all derived destination directories and files before mutating.
            for rel_dir in rel_dirs:
                target_dir = _revalidate_derived_path(
                    dest / rel_dir,
                    self._roots,
                    must_exist=False,
                )
                if target_dir.exists() and not target_dir.is_dir():
                    raise ToolExecutionError(
                        f"Directory copy conflict: '{target_dir}' exists as a file."
                    )
            for rel_file, _ in rel_files:
                target_file = _revalidate_derived_path(
                    dest / rel_file,
                    self._roots,
                    must_exist=False,
                )
                if target_file.exists() and target_file.is_dir():
                    raise ToolExecutionError(
                        f"Directory copy conflict: '{target_file}' exists as a directory."
                    )
            stage_dir = Path(tempfile.mkdtemp(prefix=".aura_copystage_", dir=str(dest.parent)))
            rollback_dir = Path(tempfile.mkdtemp(prefix=".aura_copyrb_", dir=str(dest.parent)))
            rollback_complete = True
            created_dirs: list[Path] = []
            created_files: list[Path] = []
            backed_up: list[tuple[Path, Path]] = []
            try:
                for rel_dir in rel_dirs:
                    (stage_dir / rel_dir).mkdir(parents=True, exist_ok=True)
                for rel_file, expected_size in rel_files:
                    src_file = source / rel_file
                    _ensure_not_reparse(src_file, label="Source file")
                    staged_file = stage_dir / rel_file
                    staged_file.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_file, staged_file)
                    if staged_file.stat().st_size != expected_size:
                        raise ToolExecutionError(
                            f"Staged copy verification failed for '{rel_file}'."
                        )
                if source_id is not None and get_windows_file_identity(source) != source_id:
                    raise PathSecurityError(f"Source '{source}' changed identity during copy.")
                for rel_dir in rel_dirs:
                    target_dir = _revalidate_derived_path(
                        dest / rel_dir, self._roots, must_exist=False
                    )
                    if not target_dir.exists():
                        target_dir.mkdir(parents=True, exist_ok=True)
                        created_dirs.append(target_dir)
                for idx, (rel_file, _sz) in enumerate(rel_files):
                    staged_file = stage_dir / rel_file
                    target_file = _revalidate_derived_path(
                        dest / rel_file, self._roots, must_exist=False
                    )
                    if target_file.exists():
                        backup_copy = rollback_dir / f"orig_{idx}"
                        os.replace(target_file, backup_copy)
                        backed_up.append((backup_copy, target_file))
                    try:
                        os.replace(staged_file, target_file)
                    except OSError as exc:
                        raise ToolExecutionError(
                            f"Failed committing copied file '{target_file}': {exc}"
                        ) from exc
                    if not any(dst_p == target_file for _, dst_p in backed_up):
                        created_files.append(target_file)
            except Exception as exc:
                unrecovered: list[str] = []
                for new_file in reversed(created_files):
                    try:
                        new_file.unlink(missing_ok=True)
                    except OSError as rm_exc:
                        rollback_complete = False
                        unrecovered.append(f"remove {new_file}: {rm_exc}")
                for backup_copy, orig_target in reversed(backed_up):
                    try:
                        if backup_copy.exists():
                            os.replace(backup_copy, orig_target)
                    except OSError as rb_exc:
                        rollback_complete = False
                        unrecovered.append(
                            f"{orig_target} (backup preserved at '{backup_copy}': {rb_exc})"
                        )
                for new_dir in reversed(created_dirs):
                    try:
                        new_dir.rmdir()
                    except OSError as cleanup_exc:
                        logger.debug(
                            "Rollback could not remove directory %s: %s",
                            new_dir,
                            cleanup_exc,
                        )
                if not rollback_complete:
                    raise ToolExecutionError(
                        f"Directory copy failed ({exc}) and rollback was incomplete. "
                        f"Recovery backups preserved at '{rollback_dir}'. "
                        f"Unrecovered: {'; '.join(unrecovered)}"
                    ) from exc
                raise
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)
                if rollback_complete:
                    shutil.rmtree(rollback_dir, ignore_errors=True)

        return CopyPathOutput(
            source_path=str(source),
            destination_path=str(dest),
            is_directory=True,
            files_copied=len(rel_files),
            bytes_copied=total_bytes,
        )

    async def execute(self, params: CopyPathInput) -> CopyPathOutput:
        return await asyncio.to_thread(self._run_sync, params)


class MovePathInput(StrictToolModel):
    """Input model for moving a file or folder inside approved directories."""

    source_path: str = Field(min_length=1, max_length=600)
    destination_path: str = Field(min_length=1, max_length=600)
    overwrite: bool = False


class MovePathOutput(StrictToolModel):
    """Result of moving a file or folder."""

    source_path: str
    destination_path: str


class MovePathTool(BaseTool[MovePathInput, MovePathOutput]):
    """Move a file or directory between approved directories without escaping roots."""

    def __init__(self, approved_directories: Sequence[Path] = ()) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._metadata = ToolMetadata(
            name="move_path",
            description="Move a file or folder between approved directories.",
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
    def input_model(self) -> type[MovePathInput]:
        return MovePathInput

    @property
    def output_model(self) -> type[MovePathOutput]:
        return MovePathOutput

    def _run_sync(self, params: MovePathInput) -> MovePathOutput:
        source = _resolve_approved_path(params.source_path, self._roots, must_exist=True)
        if source in self._roots:
            raise ToolExecutionError("Cannot move a configured approved root directory.")
        _ensure_not_reparse(source, label="Source path")
        source_id = get_windows_file_identity(source)
        source_is_dir = source.is_dir()

        dest = _resolve_approved_path(params.destination_path, self._roots, must_exist=False)
        _ensure_not_reparse(dest, label="Destination path")

        if dest.exists() and dest.is_dir():
            if _same_filesystem_entry(source, dest):
                raise ToolExecutionError("source_path and destination_path must differ.")
            dest = _revalidate_derived_path(dest / source.name, self._roots, must_exist=False)

        if source == dest or (dest.exists() and _same_filesystem_entry(source, dest)):
            raise ToolExecutionError("source_path and destination_path must differ.")
        if source_is_dir and dest.is_relative_to(source):
            raise ToolExecutionError("Cannot move a directory into itself.")

        if dest.exists():
            if dest.is_dir():
                raise ToolExecutionError(f"Cannot overwrite existing directory '{dest}'.")
            if source_is_dir:
                raise ToolExecutionError(
                    f"Cannot move directory '{source}' over existing file '{dest}'."
                )
            if not params.overwrite:
                raise ToolExecutionError(
                    f"Destination '{dest}' already exists and overwrite=False."
                )

        if source_is_dir:
            # Verify no reparse points or junctions are hidden inside the moved tree.
            _scan_directory_tree_safely(
                source,
                max_files=100_000,
                max_total_bytes=10 * 1024 * 1024 * 1024,
            )

        dest.parent.mkdir(parents=True, exist_ok=True)
        _revalidate_derived_path(dest.parent, self._roots, must_exist=True)
        _revalidate_derived_path(dest, self._roots, must_exist=False)

        if not source.exists():
            raise ToolExecutionError(f"Source '{source}' disappeared before move.")
        if source_id is not None and get_windows_file_identity(source) != source_id:
            raise PathSecurityError(f"Source '{source}' changed identity before move.")

        if not source_is_dir:
            expected_size = source.stat().st_size
            try:
                os.replace(source, dest)
            except OSError as exc:
                if not _is_cross_device_error(exc):
                    raise ToolExecutionError(
                        f"Move failed for '{source}' -> '{dest}': {exc}"
                    ) from exc
                fd, tmp_name = tempfile.mkstemp(prefix=".aura_move_", dir=str(dest.parent))
                os.close(fd)
                tmp_path = Path(tmp_name)
                try:
                    shutil.copy2(source, tmp_path)
                    if tmp_path.stat().st_size != expected_size:
                        raise ToolExecutionError(
                            f"Cross-volume move verification failed for '{dest}'."
                        )
                    if source_id is not None and get_windows_file_identity(source) != source_id:
                        raise PathSecurityError(
                            f"Source '{source}' changed identity during cross-volume move."
                        )
                    _revalidate_derived_path(dest, self._roots, must_exist=False)
                    os.replace(tmp_path, dest)
                except Exception:
                    tmp_path.unlink(missing_ok=True)
                    raise
                _ensure_not_reparse(source, label="Source path")
                if source_id is not None and get_windows_file_identity(source) != source_id:
                    raise PathSecurityError(
                        f"Source '{source}' changed identity before removal after cross-volume "
                        "move; refusing to delete swapped path."
                    ) from None
                try:
                    source.unlink()
                except OSError as unlink_exc:
                    raise ToolExecutionError(
                        f"Cross-volume move copied and verified '{dest}', but failed to remove "
                        f"source '{source}' ({unlink_exc}); both paths currently exist."
                    ) from unlink_exc
        else:
            try:
                os.rename(source, dest)
            except OSError as exc:
                if not _is_cross_device_error(exc):
                    raise ToolExecutionError(
                        f"Directory move failed for '{source}' -> '{dest}': {exc}"
                    ) from exc
                rel_dirs, rel_files, _total = _scan_directory_tree_safely(
                    source,
                    max_files=100_000,
                    max_total_bytes=10 * 1024 * 1024 * 1024,
                )
                stage_dir = Path(tempfile.mkdtemp(prefix=".aura_movedir_", dir=str(dest.parent)))
                try:
                    for rel_dir in rel_dirs:
                        (stage_dir / rel_dir).mkdir(parents=True, exist_ok=True)
                    for rel_file, exp_sz in rel_files:
                        src_f = source / rel_file
                        _ensure_not_reparse(src_f, label="Source file")
                        dst_f = stage_dir / rel_file
                        dst_f.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(src_f, dst_f)
                        if dst_f.stat().st_size != exp_sz:
                            raise ToolExecutionError(
                                f"Cross-volume directory move verification failed for '{rel_file}'."
                            )
                    if source_id is not None and get_windows_file_identity(source) != source_id:
                        raise PathSecurityError(
                            f"Source '{source}' changed identity during cross-volume move."
                        )
                    _revalidate_derived_path(dest, self._roots, must_exist=False)
                    os.rename(stage_dir, dest)
                except Exception:
                    shutil.rmtree(stage_dir, ignore_errors=True)
                    raise
                _ensure_not_reparse(source, label="Source directory")
                if source_id is not None and get_windows_file_identity(source) != source_id:
                    raise PathSecurityError(
                        f"Source '{source}' changed identity before cleanup after cross-volume "
                        "move; refusing to remove swapped directory."
                    ) from None
                try:
                    shutil.rmtree(source)
                except OSError as rm_exc:
                    raise ToolExecutionError(
                        f"Cross-volume directory move committed '{dest}', but failed to remove "
                        f"source '{source}' ({rm_exc}); both directories currently exist."
                    ) from rm_exc

        return MovePathOutput(source_path=str(source), destination_path=str(dest))

    async def execute(self, params: MovePathInput) -> MovePathOutput:
        return await asyncio.to_thread(self._run_sync, params)


class PlannedFileMove(StrictToolModel):
    """One proposed or executed file relocation inside a folder organization plan."""

    source_path: str
    destination_path: str
    category: str


class OrganizeFolderInput(StrictToolModel):
    """Input model for previewing or applying folder organization by file type."""

    directory: str = Field(min_length=1, max_length=600)
    categories: tuple[str, ...] = ()
    max_moves: int = Field(default=100, ge=1, le=500)


class PreviewOrganizeFolderOutput(StrictToolModel):
    """Non-destructive preview of proposed file moves in a directory."""

    directory: str
    planned_moves: tuple[PlannedFileMove, ...]
    skipped_files: tuple[str, ...]
    total_planned: int = Field(ge=0)


class ApplyOrganizeFolderOutput(StrictToolModel):
    """Executed summary after organizing a directory into category subfolders."""

    directory: str
    moved_files: tuple[PlannedFileMove, ...]
    skipped_files: tuple[str, ...]
    total_moved: int = Field(ge=0)


def _compute_organize_plan(
    directory: Path,
    roots: tuple[Path, ...],
    *,
    allowed_categories: tuple[str, ...],
    max_moves: int,
) -> tuple[list[PlannedFileMove], list[str]]:
    _ensure_not_reparse(directory, label="Directory")
    if not directory.is_dir():
        raise ToolExecutionError(f"Directory '{directory}' does not exist.")
    cat_filter = {c.strip().lower() for c in allowed_categories if c.strip()}
    planned: list[PlannedFileMove] = []
    skipped: list[str] = []
    reserved_dests: set[str] = set()

    with os.scandir(directory) as it:
        entries = sorted(it, key=lambda e: (e.name.lower(), e.name))

    for entry in entries:
        entry_path = Path(entry.path)
        if entry.name.startswith("."):
            continue
        if is_reparse_point_or_symlink(entry_path):
            skipped.append(f"{entry.name} (skipped: symbolic link or reparse point)")
            continue
        if not entry.is_file(follow_symlinks=False):
            continue

        category = _categorize_filename(entry_path)
        if cat_filter and category not in cat_filter:
            skipped.append(entry.name)
            continue

        cat_dir = directory / category
        if is_reparse_point_or_symlink(cat_dir):
            raise PathSecurityError(
                f"Organization target folder '{category}' is a symbolic link or reparse point."
            )
        if cat_dir.exists() and not cat_dir.is_dir():
            skipped.append(f"{entry.name} (category path '{category}' is a file)")
            continue

        dest = _revalidate_derived_path(cat_dir / entry.name, roots, must_exist=False)
        dest_key = str(dest).lower()
        if dest.exists() or dest_key in reserved_dests:
            skipped.append(f"{entry.name} (collision at {category}/{entry.name})")
            continue

        reserved_dests.add(dest_key)
        planned.append(
            PlannedFileMove(
                source_path=str(entry_path.resolve()),
                destination_path=str(dest),
                category=category,
            )
        )
        if len(planned) >= max_moves:
            break
    return planned, skipped


class PreviewOrganizeFolderTool(BaseTool[OrganizeFolderInput, PreviewOrganizeFolderOutput]):
    """Preview how direct files in an approved folder would be organized by type."""

    def __init__(self, approved_directories: Sequence[Path] = ()) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._metadata = ToolMetadata(
            name="preview_organize_folder",
            description=(
                "Preview non-destructively how files in an approved directory "
                "would be grouped into category subfolders."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[OrganizeFolderInput]:
        return OrganizeFolderInput

    @property
    def output_model(self) -> type[PreviewOrganizeFolderOutput]:
        return PreviewOrganizeFolderOutput

    def _run_sync(self, params: OrganizeFolderInput) -> PreviewOrganizeFolderOutput:
        target_dir = _resolve_approved_path(
            params.directory,
            self._roots,
            must_exist=True,
        )
        planned, skipped = _compute_organize_plan(
            target_dir,
            self._roots,
            allowed_categories=params.categories,
            max_moves=params.max_moves,
        )
        return PreviewOrganizeFolderOutput(
            directory=str(target_dir),
            planned_moves=tuple(planned),
            skipped_files=tuple(skipped),
            total_planned=len(planned),
        )

    async def execute(
        self,
        params: OrganizeFolderInput,
    ) -> PreviewOrganizeFolderOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ApplyOrganizeFolderTool(BaseTool[OrganizeFolderInput, ApplyOrganizeFolderOutput]):
    """Move files in an approved folder into category subfolders without overwriting."""

    def __init__(self, approved_directories: Sequence[Path] = ()) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._metadata = ToolMetadata(
            name="apply_organize_folder",
            description=(
                "Organize files in an approved folder into category subfolders "
                "without overwriting existing files."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[OrganizeFolderInput]:
        return OrganizeFolderInput

    @property
    def output_model(self) -> type[ApplyOrganizeFolderOutput]:
        return ApplyOrganizeFolderOutput

    def _run_sync(self, params: OrganizeFolderInput) -> ApplyOrganizeFolderOutput:
        target_dir = _resolve_approved_path(
            params.directory,
            self._roots,
            must_exist=True,
        )
        planned, skipped = _compute_organize_plan(
            target_dir,
            self._roots,
            allowed_categories=params.categories,
            max_moves=params.max_moves,
        )
        executed: list[PlannedFileMove] = []
        for move in planned:
            src = Path(move.source_path)
            if not src.exists():
                skipped.append(f"{src.name} (source disappeared before move)")
                continue
            _ensure_not_reparse(src, label="Source file")
            cat_dir = _revalidate_derived_path(
                target_dir / move.category,
                self._roots,
                must_exist=False,
            )
            if cat_dir.exists() and not cat_dir.is_dir():
                skipped.append(f"{src.name} (category path '{move.category}' is a file)")
                continue
            dst = _revalidate_derived_path(
                cat_dir / src.name,
                self._roots,
                must_exist=False,
            )
            if dst.exists():
                skipped.append(f"{src.name} (destination appeared before move)")
                continue
            cat_dir.mkdir(parents=True, exist_ok=True)
            _revalidate_derived_path(cat_dir, self._roots, must_exist=True)
            _revalidate_derived_path(dst, self._roots, must_exist=False)
            try:
                os.rename(src, dst)
            except FileNotFoundError:
                skipped.append(f"{src.name} (source disappeared before move)")
                continue
            executed.append(move)

        return ApplyOrganizeFolderOutput(
            directory=str(target_dir),
            moved_files=tuple(executed),
            skipped_files=tuple(skipped),
            total_moved=len(executed),
        )

    async def execute(self, params: OrganizeFolderInput) -> ApplyOrganizeFolderOutput:
        return await asyncio.to_thread(self._run_sync, params)


ProjectTemplate = Literal[
    "python_package",
    "python_cli",
    "web_static",
    "notes_workspace",
]


class CreateProjectStructureInput(StrictToolModel):
    """Input model for scaffolding a clean project directory tree."""

    root_dir: str = Field(min_length=1, max_length=600)
    project_name: str = Field(min_length=1, max_length=80)
    template: ProjectTemplate = "python_package"
    extra_directories: tuple[str, ...] = ()


class CreateProjectStructureOutput(StrictToolModel):
    """Summary of created project folders and starter files."""

    project_root: str
    template: str
    created_directories: tuple[str, ...]
    created_files: tuple[str, ...]


class CreateProjectStructureTool(
    BaseTool[CreateProjectStructureInput, CreateProjectStructureOutput]
):
    """Scaffold a starter project folder structure inside an approved directory."""

    def __init__(self, approved_directories: Sequence[Path] = ()) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._metadata = ToolMetadata(
            name="create_project_structure",
            description=(
                "Create a starter project folder and file structure inside an approved directory."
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
    def input_model(self) -> type[CreateProjectStructureInput]:
        return CreateProjectStructureInput

    @property
    def output_model(self) -> type[CreateProjectStructureOutput]:
        return CreateProjectStructureOutput

    @staticmethod
    def _template_layout(
        template: ProjectTemplate,
        project_name: str,
    ) -> tuple[tuple[str, ...], dict[str, str]]:
        pkg = project_name.lower().replace("-", "_").replace(" ", "_")
        if template == "python_package":
            return (
                (f"src/{pkg}", "tests", "docs"),
                {
                    "README.md": f"# {project_name}\n",
                    f"src/{pkg}/__init__.py": f'"""{project_name} package."""\n',
                    "tests/__init__.py": "",
                },
            )
        if template == "python_cli":
            return (
                (f"src/{pkg}", "tests", "scripts"),
                {
                    "README.md": f"# {project_name}\n",
                    f"src/{pkg}/__init__.py": "",
                    f"src/{pkg}/cli.py": "def main() -> int:\n    return 0\n",
                },
            )
        if template == "web_static":
            return (
                ("assets/css", "assets/js", "assets/images"),
                {
                    "README.md": f"# {project_name}\n",
                    "index.html": f"<!doctype html>\n<title>{project_name}</title>\n",
                    "assets/css/styles.css": "/* Styles */\n",
                },
            )
        return (
            ("inbox", "topics", "references", "archive"),
            {
                "README.md": f"# {project_name} Notes\n",
                "topics/index.md": "# Topics\n",
            },
        )

    def _run_sync(
        self,
        params: CreateProjectStructureInput,
    ) -> CreateProjectStructureOutput:
        base = _resolve_approved_path(params.root_dir, self._roots, must_exist=True)
        _ensure_not_reparse(base, label="Root directory")
        if not base.is_dir():
            raise ToolExecutionError(f"Root directory '{base}' does not exist.")
        clean_name = _validate_single_name(
            params.project_name,
            field_label="project_name",
        )
        project_root = _revalidate_derived_path(
            base / clean_name,
            self._roots,
            must_exist=False,
        )
        if project_root.exists() and not project_root.is_dir():
            raise ToolExecutionError(f"Project path '{project_root}' already exists as a file.")

        dirs, files = self._template_layout(params.template, clean_name)
        all_dirs = list(dirs)
        for extra in params.extra_directories:
            rel = Path(extra)
            if rel.is_absolute() or ".." in rel.parts or not rel.parts:
                raise ToolExecutionError(f"Extra directory '{extra}' must be a safe relative path.")
            for part in rel.parts:
                validate_path_component(part)
            all_dirs.append(rel.as_posix())

        # Pre-validate every derived target directory and file against reparse redirection.
        validated_dirs: list[Path] = []
        for rel_dir in all_dirs:
            target_dir = _revalidate_derived_path(
                project_root / rel_dir,
                self._roots,
                must_exist=False,
            )
            if not target_dir.is_relative_to(project_root):
                raise PathSecurityError(f"Directory '{rel_dir}' escapes project root.")
            if target_dir.exists() and not target_dir.is_dir():
                raise ToolExecutionError(f"Directory path '{target_dir}' exists as a file.")
            validated_dirs.append(target_dir)

        validated_files: list[tuple[Path, str]] = []
        for rel_file, body in files.items():
            target_file = _revalidate_derived_path(
                project_root / rel_file,
                self._roots,
                must_exist=False,
            )
            if not target_file.is_relative_to(project_root):
                raise PathSecurityError(f"File '{rel_file}' escapes project root.")
            if target_file.exists() and target_file.is_dir():
                raise ToolExecutionError(f"Starter file path '{target_file}' exists as a dir.")
            validated_files.append((target_file, body))

        project_root.mkdir(parents=True, exist_ok=True)
        created_dirs: list[str] = []
        for target_dir in validated_dirs:
            _revalidate_derived_path(target_dir, self._roots, must_exist=False)
            if not target_dir.exists():
                target_dir.mkdir(parents=True, exist_ok=True)
                created_dirs.append(str(target_dir))

        created_files: list[str] = []
        for target_file, body in validated_files:
            _revalidate_derived_path(target_file, self._roots, must_exist=False)
            if not target_file.exists():
                _atomic_write_bytes(
                    target_file,
                    body.encode("utf-8"),
                    self._roots,
                    overwrite=False,
                    create_parents=True,
                )
                created_files.append(str(target_file))

        return CreateProjectStructureOutput(
            project_root=str(project_root),
            template=params.template,
            created_directories=tuple(created_dirs),
            created_files=tuple(created_files),
        )

    async def execute(
        self,
        params: CreateProjectStructureInput,
    ) -> CreateProjectStructureOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ExtractArchiveInput(StrictToolModel):
    """Input model for safely extracting a .zip archive inside approved directories."""

    archive_path: str = Field(min_length=1, max_length=600)
    extract_to: str = Field(min_length=1, max_length=600)
    overwrite: bool = False


class ExtractArchiveOutput(StrictToolModel):
    """Summary of safely extracted archive files."""

    archive_path: str
    extract_to: str
    extracted_files: tuple[str, ...]
    file_count: int = Field(ge=0)
    total_bytes: int = Field(ge=0)


class ExtractArchiveTool(BaseTool[ExtractArchiveInput, ExtractArchiveOutput]):
    """Extract .zip archives transactionally with Zip Slip, Windows, and bomb guards."""

    def __init__(
        self,
        approved_directories: Sequence[Path] = (),
        *,
        max_files: int = 200,
        max_total_bytes: int = 50 * 1024 * 1024,
        max_compression_ratio: float = 100.0,
    ) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._max_files = max(1, max_files)
        self._max_total_bytes = max(1024, max_total_bytes)
        self._max_compression_ratio = max(10.0, max_compression_ratio)
        self._metadata = ToolMetadata(
            name="extract_archive",
            description=(
                "Safely extract a .zip archive into an approved directory with "
                "Zip Slip, symlink, Windows-name, and transactional rollback protections."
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
    def input_model(self) -> type[ExtractArchiveInput]:
        return ExtractArchiveInput

    @property
    def output_model(self) -> type[ExtractArchiveOutput]:
        return ExtractArchiveOutput

    @staticmethod
    def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
        mode = info.external_attr >> 16
        return stat.S_ISLNK(mode)

    @staticmethod
    def _parse_member_parts(raw_name: str) -> tuple[str, ...]:
        """Parse and validate a ZIP member name into safe Windows-compatible parts."""
        if not raw_name or "\x00" in raw_name:
            raise PathSecurityError(f"Unsafe archive entry {raw_name!r} rejected.")
        normalized = raw_name.replace("\\", "/")
        if normalized.startswith("/") or normalized.startswith("//"):
            raise PathSecurityError(f"Unsafe archive entry '{raw_name}' rejected (Zip Slip).")
        if len(normalized) >= 2 and normalized[1] == ":" and normalized[0].isalpha():
            raise PathSecurityError(f"Unsafe archive entry '{raw_name}' rejected (drive path).")

        raw_parts = [part for part in normalized.split("/") if part not in ("", ".")]
        if not raw_parts:
            return ()
        for part in raw_parts:
            if part == "..":
                raise PathSecurityError(f"Unsafe archive entry '{raw_name}' rejected (Zip Slip).")
            validate_path_component(part)
        return tuple(raw_parts)

    def _validate_archive_members(
        self,
        members: list[zipfile.ZipInfo],
        extract_root: Path,
        *,
        overwrite: bool,
    ) -> tuple[list[Path], list[tuple[zipfile.ZipInfo, Path, Path]]]:
        """Validate all archive entries before staging or touching destination paths."""
        file_entries: list[tuple[zipfile.ZipInfo, Path, Path]] = []
        dir_rel_paths: list[Path] = []
        seen_file_keys: dict[str, str] = {}
        seen_dir_keys: set[str] = set()
        declared_total = 0

        for info in members:
            if self._is_zip_symlink(info):
                raise PathSecurityError(
                    f"Archive member '{info.filename}' is a symbolic link and cannot be extracted."
                )

            parts = self._parse_member_parts(info.filename)
            if not parts:
                if info.is_dir():
                    continue
                raise PathSecurityError(f"Unsafe empty archive entry {info.filename!r} rejected.")

            rel = Path(*parts)
            norm_key = "/".join(parts).lower()

            if info.is_dir():
                if norm_key in seen_file_keys:
                    raise ToolExecutionError(
                        f"Archive conflict: '{info.filename}' collides with file "
                        f"'{seen_file_keys[norm_key]}'."
                    )
                for depth in range(1, len(parts) + 1):
                    prefix_key = "/".join(parts[:depth]).lower()
                    if prefix_key in seen_file_keys:
                        raise ToolExecutionError(
                            f"Archive file/directory conflict at '{info.filename}'."
                        )
                    seen_dir_keys.add(prefix_key)
                dir_rel_paths.append(rel)
                continue

            if norm_key in seen_file_keys:
                raise ToolExecutionError(
                    f"Archive contains duplicate or case-colliding path '{info.filename}' "
                    f"(conflicts with '{seen_file_keys[norm_key]}')."
                )
            if norm_key in seen_dir_keys:
                raise ToolExecutionError(
                    f"Archive file/directory conflict: '{info.filename}' collides with a directory."
                )
            for depth in range(1, len(parts)):
                ancestor_key = "/".join(parts[:depth]).lower()
                if ancestor_key in seen_file_keys:
                    raise ToolExecutionError(
                        f"Archive file/directory conflict: parent of '{info.filename}' "
                        f"collides with file '{seen_file_keys[ancestor_key]}'."
                    )
                seen_dir_keys.add(ancestor_key)
            seen_file_keys[norm_key] = info.filename

            if len(file_entries) + 1 > self._max_files:
                raise ToolExecutionError(
                    f"Archive contains more than max_files ({self._max_files}) files."
                )

            declared_total += info.file_size
            if declared_total > self._max_total_bytes:
                raise ToolExecutionError(
                    f"Archive uncompressed size exceeds limit ({self._max_total_bytes} bytes)."
                )
            if info.file_size > 64 * 1024:
                ratio = info.file_size / max(1, info.compress_size)
                if ratio > self._max_compression_ratio:
                    raise ToolExecutionError(
                        f"Archive entry '{info.filename}' exceeds safe compression "
                        f"ratio ({ratio:.1f}x)."
                    )

            target = _revalidate_derived_path(
                extract_root / rel,
                self._roots,
                must_exist=False,
            )
            if not target.is_relative_to(extract_root):
                raise PathSecurityError(
                    f"Archive entry '{info.filename}' escapes extraction directory."
                )
            if target.exists():
                if target.is_dir():
                    raise ToolExecutionError(
                        f"Extraction conflict: target '{target}' exists as a directory."
                    )
                if not overwrite:
                    raise ToolExecutionError(
                        f"Extraction target '{target}' already exists and overwrite=False."
                    )
            for ancestor in target.parents:
                if ancestor == extract_root:
                    break
                if ancestor.exists() and not ancestor.is_dir():
                    raise ToolExecutionError(
                        f"Extraction conflict: parent '{ancestor}' exists as a file."
                    )

            file_entries.append((info, rel, target))

        # Validate explicit directory entries against destination reparse points and files.
        for rel_dir in dir_rel_paths:
            dest_dir = _revalidate_derived_path(
                extract_root / rel_dir,
                self._roots,
                must_exist=False,
            )
            if not dest_dir.is_relative_to(extract_root):
                raise PathSecurityError(f"Archive directory '{rel_dir}' escapes extraction root.")
            if dest_dir.exists() and not dest_dir.is_dir():
                raise ToolExecutionError(
                    f"Extraction conflict: directory '{dest_dir}' exists as a file."
                )

        return dir_rel_paths, file_entries

    def _stage_archive(
        self,
        zf: zipfile.ZipFile,
        stage_dir: Path,
        dir_rel_paths: list[Path],
        file_entries: list[tuple[zipfile.ZipInfo, Path, Path]],
    ) -> int:
        """Stream archive entries into stage_dir while enforcing actual byte & ratio caps."""
        for rel_dir in dir_rel_paths:
            (stage_dir / rel_dir).mkdir(parents=True, exist_ok=True)

        actual_total = 0
        for info, rel, _target in file_entries:
            staged_file = stage_dir / rel
            staged_file.parent.mkdir(parents=True, exist_ok=True)
            entry_bytes = 0
            try:
                with zf.open(info, mode="r") as src_stream, staged_file.open("wb") as out:
                    while True:
                        chunk = src_stream.read(65536)
                        if not chunk:
                            break
                        entry_bytes += len(chunk)
                        actual_total += len(chunk)
                        if actual_total > self._max_total_bytes:
                            raise ToolExecutionError(
                                f"Archive uncompressed size exceeds limit "
                                f"({self._max_total_bytes} bytes) during extraction."
                            )
                        if entry_bytes > 64 * 1024:
                            actual_ratio = entry_bytes / max(1, info.compress_size)
                            if actual_ratio > self._max_compression_ratio:
                                raise ToolExecutionError(
                                    f"Archive entry '{info.filename}' exceeds safe "
                                    f"compression ratio ({actual_ratio:.1f}x)."
                                )
                        out.write(chunk)
            except (zipfile.BadZipFile, zlib.error, RuntimeError) as exc:
                raise ToolExecutionError(
                    f"Archive entry '{info.filename}' failed integrity extraction: {exc}"
                ) from exc

        return actual_total

    def _commit_into_existing_root(
        self,
        stage_dir: Path,
        extract_root: Path,
        dir_rel_paths: list[Path],
        file_entries: list[tuple[zipfile.ZipInfo, Path, Path]],
        *,
        overwrite: bool,
        rollback_parent: Path,
    ) -> list[str]:
        """Commit staged entries into an existing directory with full rollback on failure."""
        rollback_dir = Path(tempfile.mkdtemp(prefix=".aura_zip_rb_", dir=str(rollback_parent)))
        rollback_complete = True
        created_dirs: list[Path] = []
        created_files: list[Path] = []
        backed_up: list[tuple[Path, Path]] = []

        try:
            # Ensure all needed directories exist (tracking newly created ones for rollback).
            needed_dirs: list[Path] = []
            seen_needed: set[Path] = set()
            for rel_dir in dir_rel_paths:
                cur = extract_root
                for part in rel_dir.parts:
                    cur = cur / part
                    if cur not in seen_needed:
                        seen_needed.add(cur)
                        needed_dirs.append(cur)
            for _info, rel, _target in file_entries:
                cur = extract_root
                for part in rel.parent.parts:
                    cur = cur / part
                    if cur not in seen_needed:
                        seen_needed.add(cur)
                        needed_dirs.append(cur)

            for dest_dir in needed_dirs:
                validated_dir = _revalidate_derived_path(
                    dest_dir,
                    self._roots,
                    must_exist=False,
                )
                if validated_dir.exists():
                    if not validated_dir.is_dir():
                        raise ToolExecutionError(
                            f"Extraction conflict: '{validated_dir}' exists as a file."
                        )
                else:
                    validated_dir.mkdir(exist_ok=False)
                    created_dirs.append(validated_dir)

            extracted: list[str] = []
            for idx, (_info, rel, target) in enumerate(file_entries):
                staged_file = stage_dir / rel
                validated_target = _revalidate_derived_path(
                    target,
                    self._roots,
                    must_exist=False,
                )
                if validated_target.exists():
                    if validated_target.is_dir():
                        raise ToolExecutionError(
                            f"Extraction conflict: '{validated_target}' exists as a directory."
                        )
                    if not overwrite:
                        raise ToolExecutionError(
                            f"Extraction target '{validated_target}' already exists "
                            "and overwrite=False."
                        )
                    backup_copy = rollback_dir / f"orig_{idx}"
                    os.replace(validated_target, backup_copy)
                    backed_up.append((backup_copy, validated_target))
                os.replace(staged_file, validated_target)
                if not any(dst == validated_target for _, dst in backed_up):
                    created_files.append(validated_target)
                extracted.append(str(validated_target))
            return extracted
        except Exception as exc:
            unrecovered: list[str] = []
            for new_file in reversed(created_files):
                try:
                    new_file.unlink(missing_ok=True)
                except OSError as rm_exc:
                    rollback_complete = False
                    unrecovered.append(f"remove {new_file}: {rm_exc}")
            for backup_copy, orig_target in reversed(backed_up):
                try:
                    if backup_copy.exists():
                        os.replace(backup_copy, orig_target)
                except OSError as rb_exc:
                    rollback_complete = False
                    unrecovered.append(
                        f"{orig_target} (backup preserved at '{backup_copy}': {rb_exc})"
                    )
            for new_dir in reversed(created_dirs):
                try:
                    new_dir.rmdir()
                except OSError as cleanup_exc:
                    logger.debug(
                        "Archive rollback could not remove directory %s: %s",
                        new_dir,
                        cleanup_exc,
                    )
            if not rollback_complete:
                raise ToolExecutionError(
                    f"Archive extraction failed ({exc}). Rollback incomplete; original backups "
                    f"preserved at recovery directory '{rollback_dir}'. "
                    f"Unrecovered paths: {'; '.join(unrecovered)}"
                ) from exc
            raise
        finally:
            if rollback_complete:
                shutil.rmtree(rollback_dir, ignore_errors=True)

    def _run_sync(self, params: ExtractArchiveInput) -> ExtractArchiveOutput:
        archive = _resolve_approved_path(
            params.archive_path,
            self._roots,
            must_exist=True,
        )
        _ensure_not_reparse(archive, label="Archive")
        archive_id = get_windows_file_identity(archive)
        if not archive.is_file():
            raise ToolExecutionError(f"Archive '{archive}' does not exist.")
        if archive.suffix.lower() != ".zip":
            raise ToolExecutionError(
                f"Unsupported archive format '{archive.suffix}'. Only .zip is supported."
            )

        extract_root = _resolve_approved_path(
            params.extract_to,
            self._roots,
            must_exist=False,
        )
        _ensure_not_reparse(extract_root, label="Extraction destination")
        if extract_root.exists() and not extract_root.is_dir():
            raise ToolExecutionError(
                f"Extraction destination '{extract_root}' already exists as a file."
            )

        try:
            zf = zipfile.ZipFile(archive, mode="r")
        except zipfile.BadZipFile as exc:
            raise ToolExecutionError(f"File '{archive.name}' is not a valid .zip archive.") from exc

        if archive_id is not None and get_windows_file_identity(archive) != archive_id:
            zf.close()
            raise PathSecurityError(f"Archive '{archive}' changed identity before extraction.")

        with zf:
            members = zf.infolist()
            dir_rel_paths, file_entries = self._validate_archive_members(
                members,
                extract_root,
                overwrite=params.overwrite,
            )

            # Keep staging directory on the same filesystem AND strictly inside approved roots.
            if extract_root in self._roots:
                extract_root.mkdir(parents=True, exist_ok=True)
                stage_parent = extract_root
            else:
                extract_root.parent.mkdir(parents=True, exist_ok=True)
                _revalidate_derived_path(extract_root.parent, self._roots, must_exist=True)
                stage_parent = extract_root.parent

            stage_dir = Path(tempfile.mkdtemp(prefix=".aura_zip_stage_", dir=str(stage_parent)))
            try:
                actual_total = self._stage_archive(zf, stage_dir, dir_rel_paths, file_entries)

                _revalidate_derived_path(extract_root, self._roots, must_exist=False)
                if not extract_root.exists():
                    os.rename(stage_dir, extract_root)
                    extracted = [str(target) for _, _, target in file_entries]
                else:
                    extracted = self._commit_into_existing_root(
                        stage_dir,
                        extract_root,
                        dir_rel_paths,
                        file_entries,
                        overwrite=params.overwrite,
                        rollback_parent=stage_parent,
                    )
            finally:
                if stage_dir.exists():
                    shutil.rmtree(stage_dir, ignore_errors=True)

        return ExtractArchiveOutput(
            archive_path=str(archive),
            extract_to=str(extract_root),
            extracted_files=tuple(extracted),
            file_count=len(extracted),
            total_bytes=actual_total,
        )

    async def execute(self, params: ExtractArchiveInput) -> ExtractArchiveOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_file_management_tools(
    approved_directories: Sequence[Path] = (),
) -> tuple[BaseTool, ...]:
    """Instantiate all 9 controlled file management tools for approved directories."""
    return (
        CreateDirectoryTool(approved_directories),
        WriteTextFileTool(approved_directories),
        RenamePathTool(approved_directories),
        CopyPathTool(approved_directories),
        MovePathTool(approved_directories),
        PreviewOrganizeFolderTool(approved_directories),
        ApplyOrganizeFolderTool(approved_directories),
        CreateProjectStructureTool(approved_directories),
        ExtractArchiveTool(approved_directories),
    )
