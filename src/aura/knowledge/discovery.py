"""Approved-root file discovery and incremental change fingerprinting for PKM."""

import hashlib
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from aura.knowledge.contracts import DocumentFormat
from aura.tools.path_security import (
    PathSecurityError,
    is_reparse_point_or_symlink,
    normalize_approved_roots,
    resolve_approved_path,
)

SUPPORTED_EXTENSIONS: dict[str, DocumentFormat] = {
    ".pdf": DocumentFormat.PDF,
    ".docx": DocumentFormat.DOCX,
    ".txt": DocumentFormat.TXT,
    ".log": DocumentFormat.TXT,
    ".rst": DocumentFormat.TXT,
    ".md": DocumentFormat.MARKDOWN,
    ".markdown": DocumentFormat.MARKDOWN,
    ".csv": DocumentFormat.CSV,
    ".xlsx": DocumentFormat.XLSX,
    ".json": DocumentFormat.JSON,
    ".py": DocumentFormat.PYTHON,
    ".pyi": DocumentFormat.PYTHON,
    ".js": DocumentFormat.CODE,
    ".jsx": DocumentFormat.CODE,
    ".ts": DocumentFormat.CODE,
    ".tsx": DocumentFormat.CODE,
    ".java": DocumentFormat.CODE,
    ".c": DocumentFormat.CODE,
    ".h": DocumentFormat.CODE,
    ".cpp": DocumentFormat.CODE,
    ".hpp": DocumentFormat.CODE,
    ".cs": DocumentFormat.CODE,
    ".go": DocumentFormat.CODE,
    ".rs": DocumentFormat.CODE,
    ".sql": DocumentFormat.CODE,
    ".yaml": DocumentFormat.CODE,
    ".yml": DocumentFormat.CODE,
    ".toml": DocumentFormat.CODE,
    ".ini": DocumentFormat.CODE,
    ".cfg": DocumentFormat.CODE,
    ".xml": DocumentFormat.CODE,
    ".html": DocumentFormat.CODE,
    ".htm": DocumentFormat.CODE,
    ".css": DocumentFormat.CODE,
    ".ps1": DocumentFormat.CODE,
    ".sh": DocumentFormat.CODE,
    ".bat": DocumentFormat.CODE,
    ".png": DocumentFormat.IMAGE,
    ".jpg": DocumentFormat.IMAGE,
    ".jpeg": DocumentFormat.IMAGE,
    ".webp": DocumentFormat.IMAGE,
    ".bmp": DocumentFormat.IMAGE,
}

SKIP_DIRECTORY_NAMES: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "backups",
        "dist",
        "build",
        ".idea",
        ".vscode",
    }
)

BLOCKED_SECRET_FILENAMES: frozenset[str] = frozenset(
    {
        ".env",
        ".env.local",
        ".env.development",
        ".env.production",
        ".env.test",
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "credentials.json",
        "secrets.json",
        "secrets.yaml",
        "secrets.yml",
        ".npmrc",
        ".pypirc",
        ".netrc",
    }
)

BLOCKED_SECRET_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".kdbx",
        ".jks",
        ".sqlite",
        ".sqlite3",
        ".db",
    }
)


@dataclass(frozen=True, slots=True)
class DiscoveredFile:
    """Validated file candidate inside an approved directory ready for extraction."""

    path: Path
    root_path: Path
    relative_path: str
    format_kind: DocumentFormat
    size_bytes: int
    modified_at: datetime
    sha256: str


def is_secret_filename(filename: str) -> bool:
    """Return True if a filename looks like a credential, key, or environment secret file."""
    lower = filename.strip().lower()
    if lower in BLOCKED_SECRET_FILENAMES:
        return True
    if lower.startswith(".env.") and not lower.endswith(".example"):
        return True
    suffix = Path(lower).suffix
    return suffix in BLOCKED_SECRET_EXTENSIONS


def classify_document_format(path: Path) -> DocumentFormat | None:
    """Return DocumentFormat for a supported file path, or None if unsupported/blocked."""
    if is_secret_filename(path.name):
        return None
    return SUPPORTED_EXTENSIONS.get(path.suffix.lower())


def compute_file_sha256(path: Path, *, chunk_size: int = 65_536) -> str:
    """Stream-hash a file with SHA-256 without loading oversized buffers."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def discover_supported_files(
    directory: str | Path,
    approved_directories: Sequence[Path],
    *,
    max_file_bytes: int = 20 * 1024 * 1024,
    max_files: int = 500,
    recursive: bool = True,
) -> tuple[Path, list[DiscoveredFile], list[str]]:
    """Discover supported, non-reparse files strictly inside an approved directory."""
    roots = normalize_approved_roots(approved_directories)
    resolved_root = resolve_approved_path(
        str(directory),
        roots,
        must_exist=True,
    )
    if not resolved_root.is_dir():
        raise PathSecurityError(f"Approved path '{resolved_root}' is not a directory.")

    discovered: list[DiscoveredFile] = []
    skipped: list[str] = []
    pending_dirs: list[Path] = [resolved_root]

    while pending_dirs:
        current_dir = pending_dirs.pop(0)
        try:
            with os.scandir(current_dir) as scan_it:
                entries = sorted(scan_it, key=lambda e: e.name.lower())
        except OSError as exc:
            skipped.append(f"Skipped unreadable directory '{current_dir}': {exc}")
            continue

        for entry in entries:
            entry_path = Path(entry.path)
            if is_reparse_point_or_symlink(entry_path, fail_closed=True):
                skipped.append(f"Skipped symlink/reparse point '{entry.name}'.")
                continue

            if entry.is_dir(follow_symlinks=False):
                if not recursive:
                    continue
                if entry.name.lower() in SKIP_DIRECTORY_NAMES or entry.name.startswith("."):
                    continue
                pending_dirs.append(entry_path)
                continue

            if not entry.is_file(follow_symlinks=False):
                continue

            if is_secret_filename(entry.name):
                skipped.append(f"Blocked secret file '{entry.name}'.")
                continue

            fmt = classify_document_format(entry_path)
            if fmt is None:
                continue

            if len(discovered) >= max_files:
                skipped.append(f"Reached max_files limit ({max_files}); remaining files skipped.")
                return resolved_root, discovered, skipped

            try:
                verified_path = resolve_approved_path(
                    str(entry_path),
                    roots,
                    must_exist=True,
                )
                if not verified_path.is_file():
                    continue
                stat = verified_path.stat()
            except (PathSecurityError, OSError) as exc:
                skipped.append(f"Skipped '{entry.name}': {exc}")
                continue

            if stat.st_size > max_file_bytes:
                skipped.append(
                    f"Skipped oversized file '{entry.name}' ({stat.st_size} bytes > "
                    f"{max_file_bytes})."
                )
                continue

            try:
                file_hash = compute_file_sha256(verified_path)
            except OSError as exc:
                skipped.append(f"Failed hashing '{entry.name}': {exc}")
                continue

            rel_path = verified_path.relative_to(resolved_root).as_posix()
            discovered.append(
                DiscoveredFile(
                    path=verified_path,
                    root_path=resolved_root,
                    relative_path=rel_path,
                    format_kind=fmt,
                    size_bytes=stat.st_size,
                    modified_at=datetime.fromtimestamp(stat.st_mtime, tz=UTC),
                    sha256=file_hash,
                )
            )

    return resolved_root, discovered, skipped
