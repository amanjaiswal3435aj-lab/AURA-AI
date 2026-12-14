"""Document, PDF, archive creation, format conversion, and Recycle Bin cleanup tools."""

from __future__ import annotations

import asyncio
import csv
import ctypes
import json
import logging
import os
import subprocess
import zipfile
from collections.abc import Iterable
from ctypes import wintypes
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from docx import Document as DocxDocument
from openpyxl import Workbook, load_workbook
from pydantic import Field, model_validator
from pypdf import PdfReader, PdfWriter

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
    resolve_approved_path,
)

PdfTransformOp = Literal["extract_or_reorder", "split_each_page", "compress"]

_SHERB_NOCONFIRMATION = 0x00000001
_SHERB_NOPROGRESSUI = 0x00000002
_SHERB_NOSOUND = 0x00000004

_EXCLUDED_ARCHIVE_DIRS = frozenset(
    {".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".ruff_cache"}
)
_EXCLUDED_ARCHIVE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".log")
_IMAGE_FORMATS = {
    ".png": "Png",
    ".jpg": "Jpeg",
    ".jpeg": "Jpeg",
    ".bmp": "Bmp",
    ".gif": "Gif",
    ".tiff": "Tiff",
    ".tif": "Tiff",
}


@runtime_checkable
class ExternalConversionBackend(Protocol):
    """Injectable backend for OS-native conversions (Word COM PDF, .NET image) and Recycle Bin."""

    def convert_docx_to_pdf(self, source: Path, output: Path) -> None: ...
    def convert_image_format(self, source: Path, output: Path, target_ext: str) -> None: ...
    def empty_recycle_bin(self) -> None: ...


class WindowsDocumentBackend:
    """Native Windows implementation via Word COM, .NET System.Drawing, and shell32."""

    def convert_docx_to_pdf(self, source: Path, output: Path) -> None:
        try:
            import pythoncom
            import win32com.client
        except ImportError as exc:
            raise ToolExecutionError(
                "DOCX-to-PDF conversion requires pywin32 (win32com) and Microsoft Word."
            ) from exc

        pythoncom.CoInitialize()
        word = None
        doc = None
        try:
            word = win32com.client.DispatchEx("Word.Application")
            word.Visible = False
            word.DisplayAlerts = 0
            doc = word.Documents.Open(str(source.resolve()), ReadOnly=True)
            doc.SaveAs(str(output.resolve()), FileFormat=17)  # wdFormatPDF = 17
        except Exception as exc:
            raise ToolExecutionError(
                f"DOCX-to-PDF conversion via Microsoft Word failed: {exc}"
            ) from exc
        finally:
            if doc is not None:
                try:
                    doc.Close(False)
                except Exception:
                    logging.getLogger(__name__).debug(
                        "Suppressed non-fatal exception", exc_info=True
                    )
            if word is not None:
                try:
                    word.Quit()
                except Exception:
                    logging.getLogger(__name__).debug(
                        "Suppressed non-fatal exception", exc_info=True
                    )
            pythoncom.CoUninitialize()

    def convert_image_format(self, source: Path, output: Path, target_ext: str) -> None:
        fmt_name = _IMAGE_FORMATS.get(target_ext.lower())
        if fmt_name is None:
            raise ToolExecutionError(f"Unsupported target image format '{target_ext}'.")
        src_esc = str(source.resolve()).replace("'", "''")
        dst_esc = str(output.resolve()).replace("'", "''")
        script = (
            "Add-Type -AssemblyName System.Drawing; "
            f"$img = [System.Drawing.Image]::FromFile('{src_esc}'); "
            "try { "
            f"$img.Save('{dst_esc}', [System.Drawing.Imaging.ImageFormat]::{fmt_name}) "
            "} finally { $img.Dispose() }"
        )
        res = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if res.returncode != 0 or not output.exists():
            detail = (res.stderr or res.stdout or "Image conversion failed").strip()
            raise ToolExecutionError(f"Image conversion failed: {detail}")

    def empty_recycle_bin(self) -> None:
        if os.name != "nt":
            raise ToolExecutionError("Emptying the Recycle Bin is only supported on Windows.")
        shell32 = ctypes.windll.shell32
        shell32.SHEmptyRecycleBinW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.DWORD]
        shell32.SHEmptyRecycleBinW.restype = ctypes.c_long
        flags = _SHERB_NOCONFIRMATION | _SHERB_NOPROGRESSUI | _SHERB_NOSOUND
        hr = int(shell32.SHEmptyRecycleBinW(None, None, flags))
        # 0 = S_OK; -2147418113 (0x8000FFFF) can occur on Windows when Recycle Bin is already empty
        if hr not in (0, -2147418113):
            raise ToolExecutionError(
                f"SHEmptyRecycleBinW failed with HRESULT 0x{hr & 0xFFFFFFFF:08X}."
            )


def parse_page_spec(spec: str, total_pages: int) -> tuple[int, ...]:
    """Parse 1-based page specification like '3,1-2,5' into ordered 0-based page indices."""
    if total_pages <= 0:
        raise ToolExecutionError("PDF has no pages.")
    indices: list[int] = []
    for raw_part in spec.split(","):
        part = raw_part.strip()
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            if (
                len(bounds) != 2
                or not bounds[0].strip().isdigit()
                or not bounds[1].strip().isdigit()
            ):
                raise ToolExecutionError(f"Invalid page range '{part}'.")
            start = int(bounds[0].strip())
            end = int(bounds[1].strip())
            if start < 1 or end < 1 or start > total_pages or end > total_pages:
                raise ToolExecutionError(
                    f"Page range '{part}' is out of bounds for {total_pages}-page PDF."
                )
            step = 1 if start <= end else -1
            for page_num in range(start, end + step, step):
                indices.append(page_num - 1)
        else:
            if not part.isdigit():
                raise ToolExecutionError(f"Invalid page number '{part}'.")
            page_num = int(part)
            if page_num < 1 or page_num > total_pages:
                raise ToolExecutionError(
                    f"Page {page_num} is out of bounds for {total_pages}-page PDF."
                )
            indices.append(page_num - 1)
    if not indices:
        raise ToolExecutionError(f"Page specification '{spec}' did not select any pages.")
    return tuple(indices)


def _is_excluded_archive_file(name: str) -> bool:
    low = name.lower()
    if low == ".env" or low.startswith(".env."):
        return True
    if low in {"credentials.json", "secrets.json", "id_rsa", "id_ed25519"}:
        return True
    return any(low.endswith(ext) for ext in _EXCLUDED_ARCHIVE_SUFFIXES)


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class MergePdfsInput(StrictToolModel):
    """Merge 2 to 50 approved PDF files in order into a single output PDF."""

    input_paths: tuple[str, ...] = Field(min_length=2, max_length=50)
    output_path: str = Field(min_length=1, max_length=600)
    overwrite: bool = False


class MergePdfsOutput(StrictToolModel):
    output_path: str
    input_count: int = Field(ge=2)
    total_pages: int = Field(ge=0)
    bytes_written: int = Field(ge=1)


class TransformPdfPagesInput(StrictToolModel):
    """Extract, reorder, split, or compress pages of an approved PDF document."""

    pdf_path: str = Field(min_length=1, max_length=600)
    operation: PdfTransformOp
    pages: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="1-based page list/ranges in desired order (e.g., '3,1-2,5').",
    )
    output_path: str | None = Field(default=None, min_length=1, max_length=600)
    destination_path: str | None = Field(
        default=None,
        min_length=1,
        max_length=600,
        description="Target directory for split_each_page outputs.",
    )
    compress_streams: bool = False
    overwrite: bool = False

    @model_validator(mode="after")
    def validate_transform_args(self) -> TransformPdfPagesInput:
        if self.operation == "extract_or_reorder":
            if not self.pages:
                raise ValueError("operation='extract_or_reorder' requires 'pages'.")
            if not self.output_path:
                raise ValueError("operation='extract_or_reorder' requires 'output_path'.")
        elif self.operation == "compress":
            if not self.output_path:
                raise ValueError("operation='compress' requires 'output_path'.")
        elif self.operation == "split_each_page":
            if not self.destination_path:
                raise ValueError("operation='split_each_page' requires 'destination_path'.")
        return self


class TransformPdfPagesOutput(StrictToolModel):
    operation: PdfTransformOp
    source_pages: int = Field(ge=0)
    output_files: tuple[str, ...]
    original_bytes: int = Field(ge=0)
    output_bytes: int = Field(ge=0)


class ExtractPdfTextInput(StrictToolModel):
    """Extract text and metadata from an approved PDF file."""

    pdf_path: str = Field(min_length=1, max_length=600)
    pages: str | None = Field(default=None, min_length=1, max_length=200)
    max_chars: int = Field(default=20000, ge=200, le=100000)


class ExtractPdfTextOutput(StrictToolModel):
    pdf_path: str
    total_pages: int = Field(ge=0)
    extracted_pages: tuple[int, ...]
    title: str | None = None
    author: str | None = None
    text: str
    truncated: bool = False


class CreateArchiveInput(StrictToolModel):
    """Create a compressed ZIP archive from an approved file or folder."""

    source_path: str = Field(min_length=1, max_length=600)
    archive_path: str = Field(min_length=1, max_length=600)
    exclude_sensitive: bool = True
    overwrite: bool = False


class CreateArchiveOutput(StrictToolModel):
    source_path: str
    archive_path: str
    files_archived: int = Field(ge=0)
    skipped_count: int = Field(ge=0)
    bytes_written: int = Field(ge=0)


class ConvertFileFormatInput(StrictToolModel):
    """Convert an approved file between supported document, table, or image formats."""

    source_path: str = Field(min_length=1, max_length=600)
    output_path: str = Field(min_length=1, max_length=600)
    overwrite: bool = False


class ConvertFileFormatOutput(StrictToolModel):
    source_path: str
    output_path: str
    source_format: str
    target_format: str
    bytes_written: int = Field(ge=0)


class EmptyRecycleBinInput(StrictToolModel):
    """Permanently empty the Windows Recycle Bin (DESTRUCTIVE policy tier)."""


class EmptyRecycleBinOutput(StrictToolModel):
    emptied: bool = True
    message: str


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class MergePdfsTool(BaseTool[MergePdfsInput, MergePdfsOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="merge_pdfs",
            description="Merge multiple approved PDF files in order into a single output PDF.",
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=45.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[MergePdfsInput]:
        return MergePdfsInput

    @property
    def output_model(self) -> type[MergePdfsOutput]:
        return MergePdfsOutput

    def _run_sync(self, params: MergePdfsInput) -> MergePdfsOutput:
        sources = [
            resolve_approved_path(raw, self._approved_dirs, must_exist=True)
            for raw in params.input_paths
        ]
        for src in sources:
            assert_not_reparse_point(src, label="Input PDF")
            if not src.is_file():
                raise ToolExecutionError(f"Input PDF '{src}' is not a file.")

        out_path = resolve_approved_path(params.output_path, self._approved_dirs, must_exist=False)
        if out_path.exists() and not params.overwrite:
            raise ToolExecutionError(f"Output PDF '{out_path}' already exists and overwrite=False.")

        writer = PdfWriter()
        total_pages = 0
        try:
            for src in sources:
                reader = PdfReader(str(src))
                for page in reader.pages:
                    writer.add_page(page)
                    total_pages += 1
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with out_path.open("wb") as fh:
                writer.write(fh)
        except Exception as exc:
            raise ToolExecutionError(f"Failed to merge PDFs: {exc}") from exc

        return MergePdfsOutput(
            output_path=str(out_path),
            input_count=len(sources),
            total_pages=total_pages,
            bytes_written=out_path.stat().st_size,
        )

    async def execute(self, params: MergePdfsInput) -> MergePdfsOutput:
        return await asyncio.to_thread(self._run_sync, params)


class TransformPdfPagesTool(BaseTool[TransformPdfPagesInput, TransformPdfPagesOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="transform_pdf_pages",
            description=(
                "Extract, reorder, split per page, or compress streams of an approved PDF file."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=45.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[TransformPdfPagesInput]:
        return TransformPdfPagesInput

    @property
    def output_model(self) -> type[TransformPdfPagesOutput]:
        return TransformPdfPagesOutput

    def _run_sync(self, params: TransformPdfPagesInput) -> TransformPdfPagesOutput:
        src = resolve_approved_path(params.pdf_path, self._approved_dirs, must_exist=True)
        assert_not_reparse_point(src, label="Source PDF")
        if not src.is_file():
            raise ToolExecutionError(f"Source PDF '{src}' is not a file.")
        original_bytes = src.stat().st_size

        try:
            reader = PdfReader(str(src))
        except Exception as exc:
            raise ToolExecutionError(f"Unable to read PDF '{src}': {exc}") from exc

        total_pages = len(reader.pages)
        selected = (
            parse_page_spec(params.pages, total_pages)
            if params.pages
            else tuple(range(total_pages))
        )

        if params.operation == "split_each_page":
            if not (params.destination_path is not None):
                raise ToolExecutionError("Invariant failed: params.destination_path is not None")
            dest_dir = resolve_approved_path(
                params.destination_path, self._approved_dirs, must_exist=False
            )
            dest_dir.mkdir(parents=True, exist_ok=True)
            out_files: list[str] = []
            total_out_bytes = 0
            for idx in selected:
                out_file = dest_dir / f"{src.stem}_page_{idx + 1}.pdf"
                if out_file.exists() and not params.overwrite:
                    raise ToolExecutionError(
                        f"Output file '{out_file}' already exists and overwrite=False."
                    )
                writer = PdfWriter()
                writer.add_page(reader.pages[idx])
                if params.compress_streams:
                    writer.pages[0].compress_content_streams()
                with out_file.open("wb") as fh:
                    writer.write(fh)
                out_files.append(str(out_file))
                total_out_bytes += out_file.stat().st_size
            return TransformPdfPagesOutput(
                operation=params.operation,
                source_pages=total_pages,
                output_files=tuple(out_files),
                original_bytes=original_bytes,
                output_bytes=total_out_bytes,
            )

        if not (params.output_path is not None):
            raise ToolExecutionError("Invariant failed: params.output_path is not None")
        out_path = resolve_approved_path(params.output_path, self._approved_dirs, must_exist=False)
        if out_path.exists() and not params.overwrite:
            raise ToolExecutionError(f"Output PDF '{out_path}' already exists and overwrite=False.")

        writer = PdfWriter()
        do_compress = params.operation == "compress" or params.compress_streams
        for idx in selected:
            writer.add_page(reader.pages[idx])
        if do_compress:
            for page in writer.pages:
                try:
                    page.compress_content_streams()
                except Exception:
                    logging.getLogger(__name__).debug(
                        "Suppressed non-fatal exception", exc_info=True
                    )
            if hasattr(writer, "compress_identical_objects"):
                try:
                    writer.compress_identical_objects(remove_identicals=True, remove_orphans=True)
                except Exception:
                    logging.getLogger(__name__).debug(
                        "Suppressed non-fatal exception", exc_info=True
                    )

        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("wb") as fh:
            writer.write(fh)

        return TransformPdfPagesOutput(
            operation=params.operation,
            source_pages=total_pages,
            output_files=(str(out_path),),
            original_bytes=original_bytes,
            output_bytes=out_path.stat().st_size,
        )

    async def execute(self, params: TransformPdfPagesInput) -> TransformPdfPagesOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ExtractPdfTextTool(BaseTool[ExtractPdfTextInput, ExtractPdfTextOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="extract_pdf_text",
            description="Extract text, page count, and metadata from an approved PDF document.",
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ExtractPdfTextInput]:
        return ExtractPdfTextInput

    @property
    def output_model(self) -> type[ExtractPdfTextOutput]:
        return ExtractPdfTextOutput

    def _run_sync(self, params: ExtractPdfTextInput) -> ExtractPdfTextOutput:
        src = resolve_approved_path(params.pdf_path, self._approved_dirs, must_exist=True)
        assert_not_reparse_point(src, label="PDF path")
        if not src.is_file():
            raise ToolExecutionError(f"PDF '{src}' is not a file.")

        try:
            reader = PdfReader(str(src))
        except Exception as exc:
            raise ToolExecutionError(f"Unable to read PDF '{src}': {exc}") from exc

        total_pages = len(reader.pages)
        indices = (
            parse_page_spec(params.pages, total_pages)
            if params.pages
            else tuple(range(total_pages))
        )
        chunks: list[str] = []
        for idx in indices:
            page_text = (reader.pages[idx].extract_text() or "").strip()
            chunks.append(f"--- Page {idx + 1} ---\n{page_text}")
        combined = "\n\n".join(chunks)
        truncated = len(combined) > params.max_chars
        if truncated:
            combined = combined[: params.max_chars]

        meta = reader.metadata
        title = str(meta.title) if meta and getattr(meta, "title", None) else None
        author = str(meta.author) if meta and getattr(meta, "author", None) else None

        return ExtractPdfTextOutput(
            pdf_path=str(src),
            total_pages=total_pages,
            extracted_pages=tuple(i + 1 for i in indices),
            title=title,
            author=author,
            text=combined,
            truncated=truncated,
        )

    async def execute(self, params: ExtractPdfTextInput) -> ExtractPdfTextOutput:
        return await asyncio.to_thread(self._run_sync, params)


class CreateArchiveTool(BaseTool[CreateArchiveInput, CreateArchiveOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="create_archive",
            description=(
                "Create a compressed ZIP archive from an approved file or folder, "
                "auto-excluding .env, .git, .venv, node_modules, and build caches by default."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=60.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[CreateArchiveInput]:
        return CreateArchiveInput

    @property
    def output_model(self) -> type[CreateArchiveOutput]:
        return CreateArchiveOutput

    def _run_sync(self, params: CreateArchiveInput) -> CreateArchiveOutput:
        src = resolve_approved_path(params.source_path, self._approved_dirs, must_exist=True)
        assert_not_reparse_point(src, label="Source path")
        arc = resolve_approved_path(params.archive_path, self._approved_dirs, must_exist=False)
        if arc.suffix.lower() != ".zip":
            raise ToolExecutionError("archive_path must end with '.zip'.")
        if arc.exists() and not params.overwrite:
            raise ToolExecutionError(f"Archive '{arc}' already exists and overwrite=False.")

        arc.parent.mkdir(parents=True, exist_ok=True)
        arc_resolved = arc.resolve()
        archived = 0
        skipped = 0

        with zipfile.ZipFile(arc, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if src.is_file():
                if params.exclude_sensitive and _is_excluded_archive_file(src.name):
                    skipped += 1
                else:
                    zf.write(src, arcname=src.name)
                    archived += 1
            else:
                stack = [src]
                while stack:
                    current = stack.pop()
                    with os.scandir(current) as entries:
                        for entry in sorted(entries, key=lambda e: e.name.lower()):
                            p = Path(entry.path)
                            if is_reparse_point_or_symlink(p, fail_closed=True):
                                skipped += 1
                                continue
                            if entry.is_dir(follow_symlinks=False):
                                if (
                                    params.exclude_sensitive
                                    and entry.name in _EXCLUDED_ARCHIVE_DIRS
                                ):
                                    skipped += 1
                                    continue
                                stack.append(p)
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            if p.resolve() == arc_resolved:
                                skipped += 1
                                continue
                            if params.exclude_sensitive and _is_excluded_archive_file(entry.name):
                                skipped += 1
                                continue
                            rel = p.relative_to(src)
                            zf.write(p, arcname=str(rel))
                            archived += 1

        return CreateArchiveOutput(
            source_path=str(src),
            archive_path=str(arc),
            files_archived=archived,
            skipped_count=skipped,
            bytes_written=arc.stat().st_size,
        )

    async def execute(self, params: CreateArchiveInput) -> CreateArchiveOutput:
        return await asyncio.to_thread(self._run_sync, params)


class ConvertFileFormatTool(BaseTool[ConvertFileFormatInput, ConvertFileFormatOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        backend: ExternalConversionBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._backend = backend
        self._metadata = ToolMetadata(
            name="convert_file_format",
            description=(
                "Convert approved files between DOCX, PDF, TXT, MD, XLSX, CSV, JSON, "
                "and Windows image formats (PNG/JPG/BMP/GIF/TIFF)."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=60.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ConvertFileFormatInput]:
        return ConvertFileFormatInput

    @property
    def output_model(self) -> type[ConvertFileFormatOutput]:
        return ConvertFileFormatOutput

    @staticmethod
    def _extract_docx_text(src: Path) -> str:
        doc = DocxDocument(str(src))
        return "\n".join(p.text for p in doc.paragraphs)

    @staticmethod
    def _write_text_to_docx(text: str, dst: Path) -> None:
        doc = DocxDocument()
        for line in text.splitlines():
            doc.add_paragraph(line)
        doc.save(str(dst))

    def _run_sync(self, params: ConvertFileFormatInput) -> ConvertFileFormatOutput:
        src = resolve_approved_path(params.source_path, self._approved_dirs, must_exist=True)
        assert_not_reparse_point(src, label="Source file")
        if not src.is_file():
            raise ToolExecutionError(f"Source path '{src}' is not a file.")

        dst = resolve_approved_path(params.output_path, self._approved_dirs, must_exist=False)
        if dst.exists() and not params.overwrite:
            raise ToolExecutionError(f"Output file '{dst}' already exists and overwrite=False.")

        s_ext = src.suffix.lower()
        t_ext = dst.suffix.lower()
        dst.parent.mkdir(parents=True, exist_ok=True)

        if s_ext == ".docx" and t_ext == ".pdf":
            self._backend.convert_docx_to_pdf(src, dst)
        elif s_ext == ".docx" and t_ext in {".txt", ".md"}:
            dst.write_text(self._extract_docx_text(src), encoding="utf-8")
        elif s_ext in {".txt", ".md"} and t_ext == ".docx":
            self._write_text_to_docx(src.read_text(encoding="utf-8", errors="replace"), dst)
        elif s_ext == ".pdf" and t_ext in {".txt", ".md", ".docx"}:
            reader = PdfReader(str(src))
            text = "\n\n".join((p.extract_text() or "").strip() for p in reader.pages)
            if t_ext == ".docx":
                self._write_text_to_docx(text, dst)
            else:
                dst.write_text(text, encoding="utf-8")
        elif s_ext == ".xlsx" and t_ext in {".csv", ".json"}:
            wb = load_workbook(str(src), data_only=True)
            ws = wb.active
            rows = list(ws.iter_rows(values_only=True))
            if t_ext == ".csv":
                with dst.open("w", encoding="utf-8", newline="") as fh:
                    writer = csv.writer(fh)
                    for row in rows:
                        writer.writerow(["" if v is None else v for v in row])
            else:
                headers = (
                    [str(h) if h is not None else f"col_{i}" for i, h in enumerate(rows[0])]
                    if rows
                    else []
                )
                records = [
                    {headers[i]: (row[i] if i < len(row) else None) for i in range(len(headers))}
                    for row in rows[1:]
                ]
                dst.write_text(json.dumps(records, indent=2, default=str), encoding="utf-8")
        elif s_ext == ".csv" and t_ext in {".xlsx", ".json"}:
            with src.open("r", encoding="utf-8", newline="") as fh:
                rows = list(csv.reader(fh))
            if t_ext == ".xlsx":
                wb = Workbook()
                ws = wb.active
                for row in rows:
                    ws.append(row)
                wb.save(str(dst))
            else:
                headers = rows[0] if rows else []
                records = [
                    {headers[i]: (row[i] if i < len(row) else "") for i in range(len(headers))}
                    for row in rows[1:]
                ]
                dst.write_text(json.dumps(records, indent=2), encoding="utf-8")
        elif s_ext == ".json" and t_ext in {".csv", ".xlsx"}:
            raw = json.loads(src.read_text(encoding="utf-8"))
            if not isinstance(raw, list) or not all(isinstance(r, dict) for r in raw):
                raise ToolExecutionError(
                    "JSON-to-table conversion expects a JSON array of objects."
                )
            headers: list[str] = []
            for rec in raw:
                for k in rec:
                    if str(k) not in headers:
                        headers.append(str(k))
            if t_ext == ".csv":
                with dst.open("w", encoding="utf-8", newline="") as fh:
                    writer = csv.writer(fh)
                    writer.writerow(headers)
                    for rec in raw:
                        writer.writerow([rec.get(h, "") for h in headers])
            else:
                wb = Workbook()
                ws = wb.active
                ws.append(headers)
                for rec in raw:
                    ws.append([rec.get(h, "") for h in headers])
                wb.save(str(dst))
        elif s_ext in _IMAGE_FORMATS and t_ext in _IMAGE_FORMATS:
            self._backend.convert_image_format(src, dst, t_ext)
        else:
            raise ToolExecutionError(
                f"Unsupported conversion from '{s_ext}' to '{t_ext}'. Supported pairs: "
                "docx<->txt/md, docx->pdf, pdf->txt/md/docx, xlsx<->csv<->json, "
                "and png/jpg/bmp/gif/tiff images."
            )

        return ConvertFileFormatOutput(
            source_path=str(src),
            output_path=str(dst),
            source_format=s_ext.lstrip("."),
            target_format=t_ext.lstrip("."),
            bytes_written=dst.stat().st_size,
        )

    async def execute(self, params: ConvertFileFormatInput) -> ConvertFileFormatOutput:
        return await asyncio.to_thread(self._run_sync, params)


class EmptyRecycleBinTool(BaseTool[EmptyRecycleBinInput, EmptyRecycleBinOutput]):
    def __init__(self, backend: ExternalConversionBackend) -> None:
        self._backend = backend
        self._metadata = ToolMetadata(
            name="empty_recycle_bin",
            description=("Permanently empty the Windows Recycle Bin (DESTRUCTIVE policy tier)."),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.DESTRUCTIVE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[EmptyRecycleBinInput]:
        return EmptyRecycleBinInput

    @property
    def output_model(self) -> type[EmptyRecycleBinOutput]:
        return EmptyRecycleBinOutput

    async def execute(self, params: EmptyRecycleBinInput) -> EmptyRecycleBinOutput:
        _ = params
        await asyncio.to_thread(self._backend.empty_recycle_bin)
        return EmptyRecycleBinOutput(
            emptied=True,
            message="Windows Recycle Bin emptied permanently.",
        )


def create_document_ops_tools(
    *,
    approved_directories: Iterable[Path],
    backend: ExternalConversionBackend | None = None,
) -> tuple[Tool, ...]:
    """Create PDF, archive creation, format conversion, and Recycle Bin cleanup tools."""
    active_backend = backend or WindowsDocumentBackend()
    return (
        MergePdfsTool(approved_directories),
        TransformPdfPagesTool(approved_directories),
        ExtractPdfTextTool(approved_directories),
        CreateArchiveTool(approved_directories),
        ConvertFileFormatTool(approved_directories, active_backend),
        EmptyRecycleBinTool(active_backend),
    )
