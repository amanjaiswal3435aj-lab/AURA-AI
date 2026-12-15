"""Smart file and folder organization with allowed-root enforcement and dry-run previews."""

from __future__ import annotations

import csv
import hashlib
import logging
import re
import shutil
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

logger = logging.getLogger(__name__)

_CATEGORY_EXTENSIONS: dict[str, str] = {
    ".pdf": "Documents",
    ".doc": "Documents",
    ".docx": "Documents",
    ".txt": "Documents",
    ".md": "Documents",
    ".pptx": "Documents",
    ".png": "Images",
    ".jpg": "Images",
    ".jpeg": "Images",
    ".webp": "Images",
    ".svg": "Images",
    ".gif": "Images",
    ".mp4": "Videos",
    ".mkv": "Videos",
    ".mov": "Videos",
    ".mp3": "Audio",
    ".wav": "Audio",
    ".flac": "Audio",
    ".zip": "Archives",
    ".7z": "Archives",
    ".rar": "Archives",
    ".tar": "Archives",
    ".gz": "Archives",
    ".exe": "Installers",
    ".msi": "Installers",
    ".py": "Code",
    ".js": "Code",
    ".ts": "Code",
    ".json": "Code",
    ".yaml": "Code",
    ".yml": "Code",
    ".csv": "Spreadsheets",
    ".xlsx": "Spreadsheets",
    ".xls": "Spreadsheets",
}

_REPLACE_RE = re.compile(
    r"replace\s+(?:['\"]([^'\"]+)['\"]|(\S+))\s+with\s+(?:['\"]([^'\"]*)['\"]|(\S+))",
    re.IGNORECASE,
)
_PREFIX_RE = re.compile(
    r"(?:add\s+)?prefix(?:\s+with)?\s+['\"]?([A-Za-z0-9._-]+)['\"]?",
    re.IGNORECASE,
)
_SUFFIX_RE = re.compile(
    r"(?:add\s+)?suffix(?:\s+with)?\s+['\"]?([A-Za-z0-9._-]+)['\"]?",
    re.IGNORECASE,
)
_NON_SNAKE_RE = re.compile(r"[^a-z0-9]+")


class FileOperationKind(StrEnum):
    """Supported file automation operations."""

    RENAME = "rename"
    MOVE = "move"
    DELETE_DUPLICATE = "delete_duplicate"
    CLEAN_CSV = "clean_csv"
    PDF_SPLIT = "pdf_split"
    PDF_MERGE = "pdf_merge"


@dataclass(frozen=True, slots=True)
class PlannedFileAction:
    """Previewable file mutation emitted before execution."""

    kind: FileOperationKind
    source: Path
    destination: Path | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class CsvCleanReport:
    """Summary metrics from cleaning a CSV file."""

    input_rows: int
    output_rows: int
    removed_blank_rows: int
    removed_duplicate_rows: int
    headers: list[str]


def _to_snake_case(text: str) -> str:
    cleaned = _NON_SNAKE_RE.sub("_", text.strip().lower()).strip("_")
    return cleaned or "file"


def _unique_path(candidate: Path, reserved: set[Path]) -> Path:
    if candidate not in reserved and not candidate.exists():
        reserved.add(candidate)
        return candidate
    idx = 1
    while True:
        alt = candidate.with_name(f"{candidate.stem}_{idx}{candidate.suffix}")
        if alt not in reserved and not alt.exists():
            reserved.add(alt)
            return alt
        idx += 1


def _sha256_file(path: Path, *, chunk_size: int = 65536) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


class SmartFileOrganizer:
    """Handles batch renaming, deduplication, Downloads sorting, CSV cleaning, and PDF ops."""

    def __init__(self, allowed_roots: Sequence[str | Path]) -> None:
        roots = [Path(root).resolve() for root in allowed_roots]
        if not roots:
            raise ValueError("At least one allowed root directory is required.")
        self._allowed_roots: tuple[Path, ...] = tuple(roots)

    def _ensure_allowed(self, path: str | Path) -> Path:
        resolved = Path(path).resolve()
        if not any(resolved.is_relative_to(root) for root in self._allowed_roots):
            raise PermissionError(f"Path outside approved directories: {resolved}")
        return resolved

    def plan_natural_rename(
        self,
        directory: str | Path,
        instruction: str,
        *,
        glob_pattern: str = "*",
    ) -> list[PlannedFileAction]:
        """Build a dry-run rename plan from a natural-language instruction."""
        target_dir = self._ensure_allowed(directory)
        files = sorted(p for p in target_dir.glob(glob_pattern) if p.is_file())
        if not files:
            return []

        lower = instruction.lower()
        replace_match = _REPLACE_RE.search(instruction)
        prefix_match = _PREFIX_RE.search(instruction)
        suffix_match = _SUFFIX_RE.search(instruction)
        want_snake = "snake_case" in lower or "snake case" in lower
        want_lower = "lowercase" in lower or "lower case" in lower
        want_sequence = any(
            token in lower for token in ("number sequentially", "sequential", "add sequence")
        )

        reserved: set[Path] = set()
        actions: list[PlannedFileAction] = []
        for idx, file_path in enumerate(files, start=1):
            stem = file_path.stem
            if replace_match:
                old_tok = replace_match.group(1) or replace_match.group(2)
                new_tok = (
                    replace_match.group(3)
                    if replace_match.group(3) is not None
                    else replace_match.group(4)
                )
                stem = stem.replace(old_tok, new_tok)
            if want_snake:
                stem = _to_snake_case(stem)
            elif want_lower:
                stem = stem.lower()
            if prefix_match:
                stem = f"{prefix_match.group(1)}{stem}"
            if suffix_match:
                stem = f"{stem}{suffix_match.group(1)}"
            if want_sequence:
                stem = f"{idx:03d}_{stem}"

            candidate = file_path.with_name(f"{stem}{file_path.suffix}")
            if candidate == file_path:
                reserved.add(file_path)
                continue
            final_dest = _unique_path(candidate, reserved)
            actions.append(
                PlannedFileAction(
                    kind=FileOperationKind.RENAME,
                    source=file_path,
                    destination=final_dest,
                    reason=f"Natural rename: {instruction.strip()}",
                )
            )
        return actions

    def find_duplicates(
        self,
        directory: str | Path,
        *,
        recursive: bool = True,
    ) -> dict[str, list[Path]]:
        """Identify byte-identical duplicate files using size bucketing and SHA-256."""
        target_dir = self._ensure_allowed(directory)
        iterator = target_dir.rglob("*") if recursive else target_dir.glob("*")
        by_size: dict[int, list[Path]] = defaultdict(list)
        for path in sorted(iterator):
            if not path.is_file():
                continue
            try:
                by_size[path.stat().st_size].append(path)
            except OSError as exc:
                logger.debug("Skipping unreadable file %s: %s", path, exc)

        by_hash: dict[str, list[Path]] = defaultdict(list)
        for paths in by_size.values():
            if len(paths) < 2:
                continue
            for path in paths:
                try:
                    by_hash[_sha256_file(path)].append(path)
                except OSError as exc:
                    logger.debug("Skipping unreadable duplicate candidate %s: %s", path, exc)

        return {digest: sorted(group) for digest, group in by_hash.items() if len(group) > 1}

    def plan_deduplication(
        self,
        directory: str | Path,
        *,
        recursive: bool = True,
    ) -> list[PlannedFileAction]:
        """Plan safe duplicate removal keeping the first path in each hash group."""
        duplicates = self.find_duplicates(directory, recursive=recursive)
        actions: list[PlannedFileAction] = []
        for digest, group in duplicates.items():
            keeper = group[0]
            for extra in group[1:]:
                actions.append(
                    PlannedFileAction(
                        kind=FileOperationKind.DELETE_DUPLICATE,
                        source=extra,
                        destination=None,
                        reason=f"Duplicate of {keeper.name} (sha256:{digest[:10]})",
                    )
                )
        return actions

    def plan_downloads_sort(self, downloads_dir: str | Path) -> list[PlannedFileAction]:
        """Sort top-level files in Downloads into category subfolders."""
        target_dir = self._ensure_allowed(downloads_dir)
        reserved: set[Path] = set()
        actions: list[PlannedFileAction] = []
        for item in sorted(target_dir.iterdir()):
            if not item.is_file():
                continue
            category = _CATEGORY_EXTENSIONS.get(item.suffix.lower(), "Other")
            dest_dir = target_dir / category
            dest_path = _unique_path(dest_dir / item.name, reserved)
            actions.append(
                PlannedFileAction(
                    kind=FileOperationKind.MOVE,
                    source=item,
                    destination=dest_path,
                    reason=f"Categorized as {category}",
                )
            )
        return actions

    def apply_plan(
        self,
        actions: Sequence[PlannedFileAction],
        *,
        dry_run: bool = True,
    ) -> list[PlannedFileAction]:
        """Validate and optionally execute planned file operations."""
        validated: list[PlannedFileAction] = []
        for action in actions:
            src = self._ensure_allowed(action.source)
            dst = self._ensure_allowed(action.destination) if action.destination else None
            validated.append(
                PlannedFileAction(
                    kind=action.kind,
                    source=src,
                    destination=dst,
                    reason=action.reason,
                )
            )

        if dry_run:
            return validated

        for action in validated:
            if action.kind in (FileOperationKind.RENAME, FileOperationKind.MOVE):
                if action.destination is None:
                    raise ValueError(f"Destination required for {action.kind.value}.")
                action.destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(action.source), str(action.destination))
            elif action.kind == FileOperationKind.DELETE_DUPLICATE:
                action.source.unlink(missing_ok=True)
        return validated

    def clean_csv(
        self,
        input_path: str | Path,
        output_path: str | Path,
        *,
        normalize_headers: bool = True,
        drop_duplicates: bool = True,
        fill_empty: str = "",
    ) -> CsvCleanReport:
        """Trim cells, normalize headers, drop blank/duplicate rows, and save a clean CSV."""
        src = self._ensure_allowed(input_path)
        dst = self._ensure_allowed(output_path)

        with src.open("r", encoding="utf-8", newline="") as handle:
            rows = list(csv.reader(handle))

        if not rows:
            raise ValueError("CSV file is empty.")

        raw_headers = [cell.strip() for cell in rows[0]]
        headers = [_to_snake_case(h) for h in raw_headers] if normalize_headers else raw_headers

        cleaned_rows: list[list[str]] = []
        seen: set[tuple[str, ...]] = set()
        removed_blank = 0
        removed_dupes = 0

        for row in rows[1:]:
            stripped = [cell.strip() for cell in row]
            if not any(stripped):
                removed_blank += 1
                continue
            padded = stripped + [""] * max(0, len(headers) - len(stripped))
            normalized = [cell if cell else fill_empty for cell in padded[: len(headers)]]
            key = tuple(normalized)
            if drop_duplicates and key in seen:
                removed_dupes += 1
                continue
            seen.add(key)
            cleaned_rows.append(normalized)

        dst.parent.mkdir(parents=True, exist_ok=True)
        with dst.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(headers)
            writer.writerows(cleaned_rows)

        return CsvCleanReport(
            input_rows=len(rows) - 1,
            output_rows=len(cleaned_rows),
            removed_blank_rows=removed_blank,
            removed_duplicate_rows=removed_dupes,
            headers=headers,
        )

    def merge_pdfs(
        self,
        input_paths: Sequence[str | Path],
        output_path: str | Path,
        *,
        merger: Callable[[list[Path], Path], int] | None = None,
    ) -> int:
        """Merge PDF files inside allowed roots using an injected backend or pypdf."""
        sources = [self._ensure_allowed(p) for p in input_paths]
        if len(sources) < 2:
            raise ValueError("At least two PDF files are required to merge.")
        dest = self._ensure_allowed(output_path)
        dest.parent.mkdir(parents=True, exist_ok=True)

        if merger is not None:
            return merger(sources, dest)

        try:
            from pypdf import PdfWriter
        except ImportError as exc:
            raise RuntimeError("Install 'pypdf' to merge PDF files.") from exc

        writer = PdfWriter()
        for src in sources:
            writer.append(str(src))
        with dest.open("wb") as handle:
            writer.write(handle)
        return len(writer.pages)

    def split_pdf(
        self,
        input_path: str | Path,
        output_dir: str | Path,
        *,
        splitter: Callable[[Path, Path], list[Path]] | None = None,
    ) -> list[Path]:
        """Split a PDF into single-page files inside allowed roots."""
        src = self._ensure_allowed(input_path)
        dest_dir = self._ensure_allowed(output_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)

        if splitter is not None:
            return splitter(src, dest_dir)

        try:
            from pypdf import PdfReader, PdfWriter
        except ImportError as exc:
            raise RuntimeError("Install 'pypdf' to split PDF files.") from exc

        reader = PdfReader(str(src))
        outputs: list[Path] = []
        for idx, page in enumerate(reader.pages, start=1):
            writer = PdfWriter()
            writer.add_page(page)
            page_path = dest_dir / f"{src.stem}_page_{idx:03d}.pdf"
            with page_path.open("wb") as handle:
                writer.write(handle)
            outputs.append(page_path)
        return outputs
