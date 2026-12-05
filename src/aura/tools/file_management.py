"""Controlled Windows file management tools strictly confined to approved roots."""

import asyncio
import shutil
import stat
import zipfile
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
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in approved_directories:
        resolved = raw.expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return tuple(roots)


def _resolve_approved_path(
    raw_path: str,
    roots: tuple[Path, ...],
    *,
    must_exist: bool,
) -> Path:
    """Resolve a file or directory path strictly inside approved_directories."""
    if not roots:
        raise ToolExecutionError("No approved directories are configured.")

    candidate = Path(raw_path).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
        if not any(resolved.is_relative_to(root) for root in roots):
            raise ToolExecutionError(
                f"Path '{raw_path}' is outside approved directories."
            )
        if must_exist and not resolved.exists():
            raise ToolExecutionError(f"Path '{raw_path}' does not exist.")
        return resolved

    if ".." in candidate.parts:
        raise ToolExecutionError(
            f"Path '{raw_path}' must not contain parent traversal ('..')."
        )

    if must_exist:
        for root in roots:
            resolved = (root / candidate).resolve()
            if resolved.is_relative_to(root) and resolved.exists():
                return resolved
        raise ToolExecutionError(
            f"Path '{raw_path}' was not found inside approved directories."
        )

    # For new relative paths, anchor inside the first approved root.
    primary_root = roots[0]
    resolved = (primary_root / candidate).resolve()
    if not resolved.is_relative_to(primary_root):
        raise ToolExecutionError(
            f"Path '{raw_path}' resolves outside approved directories."
        )
    return resolved


def _validate_single_name(name: str, *, field_label: str) -> str:
    """Validate a single filename or folder name with no separators or traversal."""
    cleaned = name.strip()
    if not cleaned or cleaned in {".", ".."}:
        raise ToolExecutionError(f"{field_label} must be a valid name.")
    if any(ch in _INVALID_NAME_CHARS for ch in cleaned):
        raise ToolExecutionError(
            f"{field_label} '{cleaned}' contains invalid path characters."
        )
    if Path(cleaned).name != cleaned:
        raise ToolExecutionError(
            f"{field_label} '{cleaned}' must not contain directory separators."
        )
    return cleaned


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
        if target.exists():
            if not target.is_dir():
                raise ToolExecutionError(
                    f"Path '{target}' already exists as a file."
                )
            if not params.exist_ok:
                raise ToolExecutionError(
                    f"Directory '{target}' already exists."
                )
            return CreateDirectoryOutput(
                path=str(target),
                created=False,
                already_existed=True,
            )

        if not params.parents and not target.parent.exists():
            raise ToolExecutionError(
                f"Parent directory '{target.parent}' does not exist."
            )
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
            description=(
                "Create or overwrite a UTF-8 text file inside approved directories."
            ),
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
        existed = target.exists()
        if existed:
            if target.is_dir():
                raise ToolExecutionError(f"Path '{target}' is a directory.")
            if not params.overwrite:
                raise ToolExecutionError(
                    f"File '{target}' already exists and overwrite=False."
                )

        if not target.parent.exists():
            if not params.create_parents:
                raise ToolExecutionError(
                    f"Parent directory '{target.parent}' does not exist."
                )
            target.parent.mkdir(parents=True, exist_ok=True)

        encoded = params.content.encode("utf-8")
        target.write_bytes(encoded)
        return WriteTextFileOutput(
            path=str(target),
            bytes_written=len(encoded),
            overwritten=existed,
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
        clean_name = _validate_single_name(params.new_name, field_label="new_name")
        destination = (source.parent / clean_name).resolve()
        if not any(destination.is_relative_to(root) for root in self._roots):
            raise ToolExecutionError(
                f"Renamed path '{destination}' escapes approved directories."
            )
        if destination.exists() and not params.overwrite:
            raise ToolExecutionError(
                f"Target '{destination}' already exists and overwrite=False."
            )
        if destination.exists() and destination.is_dir():
            raise ToolExecutionError(
                f"Cannot overwrite existing directory '{destination}'."
            )
        source.replace(destination)
        return RenamePathOutput(old_path=str(source), new_path=str(destination))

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

    def _run_sync(self, params: CopyPathInput) -> CopyPathOutput:
        source = _resolve_approved_path(params.source_path, self._roots, must_exist=True)
        dest = _resolve_approved_path(
            params.destination_path,
            self._roots,
            must_exist=False,
        )
        if source.is_symlink():
            raise ToolExecutionError("Copying symbolic links is not allowed.")
        if source == dest:
            raise ToolExecutionError("source_path and destination_path must differ.")

        if source.is_file():
            if dest.exists():
                if dest.is_dir():
                    dest = (dest / source.name).resolve()
                if dest.exists() and not params.overwrite:
                    raise ToolExecutionError(
                        f"Destination '{dest}' already exists and overwrite=False."
                    )
            size = source.stat().st_size
            if size > self._max_total_bytes:
                raise ToolExecutionError(
                    f"File '{source.name}' exceeds max copy limit "
                    f"({self._max_total_bytes} bytes)."
                )
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, dest)
            return CopyPathOutput(
                source_path=str(source),
                destination_path=str(dest),
                is_directory=False,
                files_copied=1,
                bytes_copied=size,
            )

        if dest.is_relative_to(source):
            raise ToolExecutionError("Cannot copy a directory into itself.")
        if dest.exists() and not params.overwrite:
            raise ToolExecutionError(
                f"Destination directory '{dest}' already exists and overwrite=False."
            )

        files: list[Path] = []
        total_bytes = 0
        for entry in sorted(source.rglob("*")):
            if entry.is_symlink():
                raise ToolExecutionError(
                    f"Refusing to copy symbolic link '{entry.name}'."
                )
            if entry.is_file():
                files.append(entry)
                total_bytes += entry.stat().st_size
                if len(files) > self._max_files:
                    raise ToolExecutionError(
                        f"Directory copy exceeds max file count ({self._max_files})."
                    )
                if total_bytes > self._max_total_bytes:
                    raise ToolExecutionError(
                        f"Directory copy exceeds max byte limit "
                        f"({self._max_total_bytes} bytes)."
                    )

        shutil.copytree(source, dest, dirs_exist_ok=params.overwrite)
        return CopyPathOutput(
            source_path=str(source),
            destination_path=str(dest),
            is_directory=True,
            files_copied=len(files),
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
        dest = _resolve_approved_path(
            params.destination_path,
            self._roots,
            must_exist=False,
        )
        if source == dest:
            raise ToolExecutionError("source_path and destination_path must differ.")
        if source.is_dir() and dest.is_relative_to(source):
            raise ToolExecutionError("Cannot move a directory into itself.")

        if dest.exists() and dest.is_dir():
            dest = (dest / source.name).resolve()
        if dest.exists():
            if not params.overwrite:
                raise ToolExecutionError(
                    f"Destination '{dest}' already exists and overwrite=False."
                )
            if dest.is_dir():
                raise ToolExecutionError(
                    f"Cannot overwrite existing directory '{dest}'."
                )
            dest.unlink()

        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(dest))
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
    *,
    allowed_categories: tuple[str, ...],
    max_moves: int,
) -> tuple[list[PlannedFileMove], list[str]]:
    if not directory.is_dir():
        raise ToolExecutionError(f"Directory '{directory}' does not exist.")
    cat_filter = {c.strip().lower() for c in allowed_categories if c.strip()}
    planned: list[PlannedFileMove] = []
    skipped: list[str] = []

    for entry in sorted(directory.iterdir()):
        if not entry.is_file() or entry.is_symlink() or entry.name.startswith("."):
            continue
        category = _categorize_filename(entry)
        if cat_filter and category not in cat_filter:
            skipped.append(entry.name)
            continue
        dest = (directory / category / entry.name).resolve()
        if dest.exists():
            skipped.append(f"{entry.name} (collision at {category}/{entry.name})")
            continue
        planned.append(
            PlannedFileMove(
                source_path=str(entry.resolve()),
                destination_path=str(dest),
                category=category,
            )
        )
        if len(planned) >= max_moves:
            break
    return planned, skipped


class PreviewOrganizeFolderTool(
    BaseTool[OrganizeFolderInput, PreviewOrganizeFolderOutput]
):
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
            allowed_categories=params.categories,
            max_moves=params.max_moves,
        )
        executed: list[PlannedFileMove] = []
        for move in planned:
            src = Path(move.source_path)
            dst = Path(move.destination_path)
            if dst.exists():
                skipped.append(f"{src.name} (destination appeared before move)")
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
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
                "Create a starter project folder and file structure inside an "
                "approved directory."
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
                    f"src/{pkg}/cli.py": 'def main() -> int:\n    return 0\n',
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
        if not base.is_dir():
            raise ToolExecutionError(f"Root directory '{base}' does not exist.")
        clean_name = _validate_single_name(
            params.project_name,
            field_label="project_name",
        )
        project_root = (base / clean_name).resolve()
        if not any(project_root.is_relative_to(root) for root in self._roots):
            raise ToolExecutionError("Project root escapes approved directories.")

        dirs, files = self._template_layout(params.template, clean_name)
        all_dirs = list(dirs)
        for extra in params.extra_directories:
            rel = Path(extra)
            if rel.is_absolute() or ".." in rel.parts:
                raise ToolExecutionError(
                    f"Extra directory '{extra}' must be a safe relative path."
                )
            all_dirs.append(rel.as_posix())

        project_root.mkdir(parents=True, exist_ok=True)
        created_dirs: list[str] = []
        for rel_dir in all_dirs:
            target_dir = (project_root / rel_dir).resolve()
            if not target_dir.is_relative_to(project_root):
                raise ToolExecutionError(f"Directory '{rel_dir}' escapes project root.")
            if not target_dir.exists():
                target_dir.mkdir(parents=True, exist_ok=True)
                created_dirs.append(str(target_dir))

        created_files: list[str] = []
        for rel_file, body in files.items():
            target_file = (project_root / rel_file).resolve()
            if not target_file.is_relative_to(project_root):
                raise ToolExecutionError(f"File '{rel_file}' escapes project root.")
            if not target_file.exists():
                target_file.parent.mkdir(parents=True, exist_ok=True)
                target_file.write_text(body, encoding="utf-8")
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
    """Extract .zip archives with Zip Slip, symlink, and zip-bomb protections."""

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
                "Zip Slip, symlink, and size-cap protections."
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

    def _run_sync(self, params: ExtractArchiveInput) -> ExtractArchiveOutput:
        archive = _resolve_approved_path(
            params.archive_path,
            self._roots,
            must_exist=True,
        )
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

        try:
            zf = zipfile.ZipFile(archive, mode="r")
        except zipfile.BadZipFile as exc:
            raise ToolExecutionError(
                f"File '{archive.name}' is not a valid .zip archive."
            ) from exc

        with zf:
            members = zf.infolist()
            file_members = [m for m in members if not m.is_dir()]
            if len(file_members) > self._max_files:
                raise ToolExecutionError(
                    f"Archive contains {len(file_members)} files, exceeding "
                    f"max_files ({self._max_files})."
                )

            validated_targets: list[tuple[zipfile.ZipInfo, Path]] = []
            declared_total = 0
            for info in file_members:
                if self._is_zip_symlink(info):
                    raise ToolExecutionError(
                        f"Archive member '{info.filename}' is a symbolic link and "
                        "cannot be extracted."
                    )
                rel = Path(info.filename)
                if rel.is_absolute() or rel.drive or ".." in rel.parts:
                    raise ToolExecutionError(
                        f"Unsafe archive entry '{info.filename}' rejected (Zip Slip)."
                    )
                target = (extract_root / rel).resolve()
                if not target.is_relative_to(extract_root):
                    raise ToolExecutionError(
                        f"Archive entry '{info.filename}' escapes extraction directory."
                    )
                if target.exists() and not params.overwrite:
                    raise ToolExecutionError(
                        f"Extraction target '{target}' already exists and overwrite=False."
                    )

                declared_total += info.file_size
                if declared_total > self._max_total_bytes:
                    raise ToolExecutionError(
                        f"Archive uncompressed size exceeds limit "
                        f"({self._max_total_bytes} bytes)."
                    )
                if info.file_size > 1024 * 1024:
                    ratio = info.file_size / max(1, info.compress_size)
                    if ratio > self._max_compression_ratio:
                        raise ToolExecutionError(
                            f"Archive entry '{info.filename}' exceeds safe compression "
                            f"ratio ({ratio:.1f}x)."
                        )
                validated_targets.append((info, target))

            extract_root.mkdir(parents=True, exist_ok=True)
            extracted: list[str] = []
            actual_total = 0

            for info, target in validated_targets:
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, mode="r") as src_stream, target.open("wb") as out:
                    while True:
                        chunk = src_stream.read(65536)
                        if not chunk:
                            break
                        actual_total += len(chunk)
                        if actual_total > self._max_total_bytes:
                            out.close()
                            target.unlink(missing_ok=True)
                            raise ToolExecutionError(
                                "Archive exceeded max uncompressed byte limit during "
                                "extraction."
                            )
                        out.write(chunk)
                extracted.append(str(target))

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
