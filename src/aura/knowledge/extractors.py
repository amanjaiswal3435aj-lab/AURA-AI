"""Format-aware text and metadata extractors preserving page, sheet, section, and line locators."""

import ast
import asyncio
import base64
import csv
import io
import json
import re
import struct
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import httpx

from aura.knowledge.contracts import (
    ChunkLocator,
    DocumentFormat,
    DocumentSection,
    ExtractedDocument,
    KnowledgeExtractionError,
)
from aura.knowledge.untrusted import sanitize_document_text

_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")


@runtime_checkable
class ImageTextExtractor(Protocol):
    """Protocol for optional local OCR or vision captioning of image documents."""

    async def extract_image_text(
        self,
        path: Path,
        *,
        width: int | None,
        height: int | None,
    ) -> tuple[str, str] | None: ...


class OllamaVisionImageExtractor:
    """Loopback-only Ollama vision adapter with pooled HTTP client for local images."""

    def __init__(
        self,
        *,
        model: str,
        base_url: str = "http://127.0.0.1:11434",
        timeout_seconds: float = 120.0,
        num_ctx: int | None = 4096,
        think: bool | None = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        from aura.ai.providers.ollama.config import OllamaProviderConfig

        self._model = model
        self._base_url = OllamaProviderConfig(base_url=base_url).base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._num_ctx = num_ctx
        self._think = think
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                trust_env=False,
                follow_redirects=False,
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def extract_image_text(
        self,
        path: Path,
        *,
        width: int | None,
        height: int | None,
    ) -> tuple[str, str] | None:
        raw_bytes = await asyncio.to_thread(path.read_bytes)
        encoded = base64.b64encode(raw_bytes).decode("ascii")
        payload = {
            "model": self._model,
            "stream": False,
            "messages": [
                {
                    "role": "user",
                    "content": (
                        "Transcribe all visible text accurately and briefly describe key "
                        "diagrams, tables, or labels in this image."
                    ),
                    "images": [encoded],
                }
            ],
        }
        if self._num_ctx is not None:
            payload["options"] = {"num_ctx": self._num_ctx}
        if self._think is not None:
            payload["think"] = self._think
        client = self._get_client()
        response = await client.post(f"{self._base_url}/api/chat", json=payload)
        response.raise_for_status()
        data = response.json()
        message = data.get("message") if isinstance(data, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str) or not content.strip():
            return None
        return content.strip(), f"ollama_vision:{self._model}"


def _read_text_with_fallback(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "utf-16", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_txt(path: Path) -> ExtractedDocument:
    raw = _read_text_with_fallback(path)
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    sections: list[DocumentSection] = []
    warnings: list[str] = []
    block_size = 40

    for start_idx in range(0, len(lines), block_size):
        slice_lines = lines[start_idx : start_idx + block_size]
        text, sec_warnings = sanitize_document_text("\n".join(slice_lines))
        if not text:
            continue
        warnings.extend(sec_warnings)
        sections.append(
            DocumentSection(
                text=text,
                locator=ChunkLocator(
                    line_start=start_idx + 1,
                    line_end=min(len(lines), start_idx + len(slice_lines)),
                    extraction_method="text_lines",
                ),
                warnings=sec_warnings,
            )
        )

    return ExtractedDocument(
        title=path.stem,
        line_count=len(lines),
        extraction_method="builtin_text",
        sections=tuple(sections),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _extract_markdown(path: Path) -> ExtractedDocument:
    raw = _read_text_with_fallback(path)
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    sections: list[DocumentSection] = []
    warnings: list[str] = []

    doc_title = path.stem
    current_heading: str | None = None
    buffer: list[str] = []
    block_start = 1

    def flush(end_line: int) -> None:
        if not buffer:
            return
        text, sec_warnings = sanitize_document_text("\n".join(buffer))
        if not text:
            return
        warnings.extend(sec_warnings)
        sections.append(
            DocumentSection(
                text=text,
                locator=ChunkLocator(
                    section_heading=current_heading,
                    line_start=block_start,
                    line_end=max(block_start, end_line),
                    extraction_method="markdown_sections",
                ),
                warnings=sec_warnings,
            )
        )

    for line_no, line in enumerate(lines, start=1):
        match = _MD_HEADING_RE.match(line.strip())
        if match:
            flush(line_no - 1)
            heading_text, _ = sanitize_document_text(match.group(2), max_chars=240)
            if doc_title == path.stem and heading_text:
                doc_title = heading_text
            current_heading = heading_text or None
            buffer = [line]
            block_start = line_no
        else:
            buffer.append(line)
    flush(len(lines))

    return ExtractedDocument(
        title=doc_title,
        line_count=len(lines),
        extraction_method="builtin_markdown",
        sections=tuple(sections),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _extract_csv(path: Path) -> ExtractedDocument:
    raw = _read_text_with_fallback(path)
    reader = csv.reader(io.StringIO(raw))
    rows = [row for row in reader if any(cell.strip() for cell in row)]
    if not rows:
        return ExtractedDocument(
            title=path.stem,
            line_count=0,
            extraction_method="builtin_csv",
        )

    header = [cell.strip() for cell in rows[0]]
    data_rows = rows[1:] if len(rows) > 1 else []
    sections: list[DocumentSection] = []
    warnings: list[str] = []

    if not data_rows:
        text, sec_warnings = sanitize_document_text("Columns: " + ", ".join(header))
        if text:
            warnings.extend(sec_warnings)
            sections.append(
                DocumentSection(
                    text=text,
                    locator=ChunkLocator(row_start=1, row_end=1, extraction_method="csv_rows"),
                    warnings=sec_warnings,
                )
            )
    else:
        batch_size = 20
        for idx in range(0, len(data_rows), batch_size):
            batch = data_rows[idx : idx + batch_size]
            formatted_lines = ["Columns: " + " | ".join(header)]
            for offset, row in enumerate(batch, start=idx + 2):
                pairs = []
                for col_idx, cell in enumerate(row):
                    col_name = header[col_idx] if col_idx < len(header) else f"col_{col_idx + 1}"
                    if cell.strip():
                        pairs.append(f"{col_name}={cell.strip()}")
                formatted_lines.append(f"Row {offset}: " + "; ".join(pairs))
            text, sec_warnings = sanitize_document_text("\n".join(formatted_lines))
            if not text:
                continue
            warnings.extend(sec_warnings)
            sections.append(
                DocumentSection(
                    text=text,
                    locator=ChunkLocator(
                        row_start=idx + 2,
                        row_end=idx + 1 + len(batch),
                        extraction_method="csv_rows",
                    ),
                    warnings=sec_warnings,
                )
            )

    return ExtractedDocument(
        title=path.stem,
        line_count=len(rows),
        extraction_method="builtin_csv",
        sections=tuple(sections),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _extract_json(path: Path) -> ExtractedDocument:
    raw = _read_text_with_fallback(path)
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    warnings: list[str] = []
    sections: list[DocumentSection] = []

    try:
        parsed: Any = json.loads(raw)
    except json.JSONDecodeError:
        text, sec_warnings = sanitize_document_text(raw)
        warnings.extend(sec_warnings)
        warnings.append("json_parse_fallback_text")
        if text:
            sections.append(
                DocumentSection(
                    text=text,
                    locator=ChunkLocator(
                        line_start=1,
                        line_end=max(1, len(lines)),
                        extraction_method="json_text_fallback",
                    ),
                    warnings=sec_warnings,
                )
            )
        return ExtractedDocument(
            title=path.stem,
            line_count=len(lines),
            extraction_method="builtin_json",
            sections=tuple(sections),
            warnings=tuple(dict.fromkeys(warnings)),
        )

    if isinstance(parsed, dict) and parsed:
        for key, value in parsed.items():
            rendered = json.dumps({str(key): value}, indent=2, ensure_ascii=True)
            text, sec_warnings = sanitize_document_text(rendered)
            if not text:
                continue
            warnings.extend(sec_warnings)
            sections.append(
                DocumentSection(
                    text=text,
                    locator=ChunkLocator(
                        section_heading=str(key)[:200],
                        extraction_method="json_keys",
                    ),
                    warnings=sec_warnings,
                )
            )
    elif isinstance(parsed, list) and parsed:
        batch_size = 15
        for idx in range(0, len(parsed), batch_size):
            batch = parsed[idx : idx + batch_size]
            rendered = json.dumps(batch, indent=2, ensure_ascii=True)
            text, sec_warnings = sanitize_document_text(rendered)
            if not text:
                continue
            warnings.extend(sec_warnings)
            sections.append(
                DocumentSection(
                    text=text,
                    locator=ChunkLocator(
                        row_start=idx + 1,
                        row_end=idx + len(batch),
                        extraction_method="json_array",
                    ),
                    warnings=sec_warnings,
                )
            )
    else:
        rendered = json.dumps(parsed, indent=2, ensure_ascii=True)
        text, sec_warnings = sanitize_document_text(rendered)
        if text:
            warnings.extend(sec_warnings)
            sections.append(
                DocumentSection(
                    text=text,
                    locator=ChunkLocator(
                        line_start=1,
                        line_end=max(1, len(lines)),
                        extraction_method="json_scalar",
                    ),
                    warnings=sec_warnings,
                )
            )

    return ExtractedDocument(
        title=path.stem,
        line_count=len(lines),
        extraction_method="builtin_json",
        sections=tuple(sections),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _extract_python(path: Path) -> ExtractedDocument:
    raw = _read_text_with_fallback(path)
    lines = raw.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    warnings: list[str] = []
    sections: list[DocumentSection] = []

    try:
        tree = ast.parse(raw)
    except SyntaxError:
        fallback = _extract_txt(path)
        return ExtractedDocument(
            title=path.name,
            line_count=len(lines),
            extraction_method="python_text_fallback",
            sections=fallback.sections,
            warnings=tuple(dict.fromkeys((*fallback.warnings, "python_syntax_fallback"))),
        )

    top_defs: list[tuple[str, int, int]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = getattr(node, "lineno", 1)
            end = getattr(node, "end_lineno", start) or start
            top_defs.append((node.name, start, end))

    if not top_defs:
        text, sec_warnings = sanitize_document_text(raw)
        if text:
            warnings.extend(sec_warnings)
            sections.append(
                DocumentSection(
                    text=text,
                    locator=ChunkLocator(
                        symbol_name="module",
                        line_start=1,
                        line_end=max(1, len(lines)),
                        extraction_method="python_ast",
                    ),
                    warnings=sec_warnings,
                )
            )
    else:
        first_start = top_defs[0][1]
        if first_start > 1:
            header_text, sec_warnings = sanitize_document_text("\n".join(lines[: first_start - 1]))
            if header_text:
                warnings.extend(sec_warnings)
                sections.append(
                    DocumentSection(
                        text=header_text,
                        locator=ChunkLocator(
                            symbol_name="module_header",
                            line_start=1,
                            line_end=first_start - 1,
                            extraction_method="python_ast",
                        ),
                        warnings=sec_warnings,
                    )
                )
        for symbol_name, start_line, end_line in top_defs:
            snippet = "\n".join(lines[start_line - 1 : end_line])
            text, sec_warnings = sanitize_document_text(snippet)
            if not text:
                continue
            warnings.extend(sec_warnings)
            sections.append(
                DocumentSection(
                    text=text,
                    locator=ChunkLocator(
                        symbol_name=symbol_name,
                        line_start=start_line,
                        line_end=end_line,
                        extraction_method="python_ast",
                    ),
                    warnings=sec_warnings,
                )
            )

    return ExtractedDocument(
        title=path.name,
        line_count=len(lines),
        extraction_method="python_ast",
        sections=tuple(sections),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _extract_code(path: Path) -> ExtractedDocument:
    doc = _extract_txt(path)
    return ExtractedDocument(
        title=path.name,
        line_count=doc.line_count,
        extraction_method="source_code_lines",
        sections=doc.sections,
        warnings=doc.warnings,
    )


def _extract_pdf(path: Path) -> ExtractedDocument:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise KnowledgeExtractionError(
            "pypdf is not installed; install 'pypdf' to extract PDF documents."
        ) from exc

    warnings: list[str] = []
    sections: list[DocumentSection] = []
    try:
        with path.open("rb") as pdf_fh:
            try:
                reader = PdfReader(pdf_fh)
            except Exception as exc:
                raise KnowledgeExtractionError(f"Failed to read PDF '{path.name}': {exc}") from exc

            if reader.is_encrypted:
                warnings.append("pdf_encrypted")
                try:
                    decrypted = reader.decrypt("")
                except Exception as exc:
                    raise KnowledgeExtractionError(
                        f"PDF '{path.name}' is password-protected and cannot be indexed."
                    ) from exc
                if not decrypted:
                    raise KnowledgeExtractionError(
                        f"PDF '{path.name}' is password-protected and cannot be indexed."
                    )

            meta = reader.metadata
            raw_title = getattr(meta, "title", None) if meta is not None else None
            raw_author = getattr(meta, "author", None) if meta is not None else None
            title, _ = sanitize_document_text(str(raw_title or path.stem), max_chars=240)
            author_clean, _ = sanitize_document_text(str(raw_author or ""), max_chars=200)

            page_count = len(reader.pages)
            for page_idx, page in enumerate(reader.pages, start=1):
                try:
                    raw_page = page.extract_text() or ""
                except Exception:
                    warnings.append(f"pdf_page_{page_idx}_extract_error")
                    continue
                text, sec_warnings = sanitize_document_text(raw_page)
                if not text:
                    continue
                warnings.extend(sec_warnings)
                sections.append(
                    DocumentSection(
                        text=text,
                        locator=ChunkLocator(page_number=page_idx, extraction_method="pypdf"),
                        warnings=sec_warnings,
                    )
                )
    except KnowledgeExtractionError:
        raise
    except OSError as exc:
        raise KnowledgeExtractionError(f"Failed to read PDF '{path.name}': {exc}") from exc

    return ExtractedDocument(
        title=title or path.stem,
        author=author_clean or None,
        page_count=page_count,
        extraction_method="pypdf",
        sections=tuple(sections),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _extract_docx(path: Path) -> ExtractedDocument:
    try:
        from docx import Document as DocxDocument
    except ImportError as exc:
        raise KnowledgeExtractionError(
            "python-docx is not installed; install 'python-docx' to extract DOCX documents."
        ) from exc

    try:
        with path.open("rb") as docx_fh:
            doc = DocxDocument(docx_fh)
    except Exception as exc:
        raise KnowledgeExtractionError(f"Failed to read DOCX '{path.name}': {exc}") from exc

    core = doc.core_properties
    raw_title = (core.title or "").strip() if core is not None else ""
    raw_author = (core.author or "").strip() if core is not None else ""
    title, _ = sanitize_document_text(raw_title or path.stem, max_chars=240)
    author_clean, _ = sanitize_document_text(raw_author, max_chars=200)

    sections: list[DocumentSection] = []
    warnings: list[str] = []
    current_heading: str | None = None
    para_buffer: list[str] = []
    first_para_idx = 1

    def flush_paras(end_para: int) -> None:
        if not para_buffer:
            return
        text, sec_warnings = sanitize_document_text("\n".join(para_buffer))
        if not text:
            return
        warnings.extend(sec_warnings)
        sections.append(
            DocumentSection(
                text=text,
                locator=ChunkLocator(
                    section_heading=current_heading,
                    paragraph_index=first_para_idx,
                    extraction_method="python_docx",
                ),
                warnings=sec_warnings,
            )
        )

    for idx, paragraph in enumerate(doc.paragraphs, start=1):
        p_text = paragraph.text.strip()
        if not p_text:
            continue
        style_name = (paragraph.style.name if paragraph.style is not None else "").lower()
        if style_name.startswith("heading") or style_name == "title":
            flush_paras(idx - 1)
            heading_clean, _ = sanitize_document_text(p_text, max_chars=240)
            if not raw_title and title == path.stem and heading_clean:
                title = heading_clean
            current_heading = heading_clean or None
            para_buffer = [p_text]
            first_para_idx = idx
        else:
            if not para_buffer:
                first_para_idx = idx
            para_buffer.append(p_text)
    flush_paras(len(doc.paragraphs))

    for table_idx, table in enumerate(doc.tables, start=1):
        table_lines: list[str] = []
        for row in table.rows:
            cells = [cell.text.strip().replace("\n", " ") for cell in row.cells]
            if any(cells):
                table_lines.append(" | ".join(cells))
        if not table_lines:
            continue
        text, sec_warnings = sanitize_document_text("\n".join(table_lines))
        if not text:
            continue
        warnings.extend(sec_warnings)
        sections.append(
            DocumentSection(
                text=text,
                locator=ChunkLocator(
                    section_heading=current_heading,
                    table_index=table_idx,
                    extraction_method="python_docx_table",
                ),
                warnings=sec_warnings,
            )
        )

    return ExtractedDocument(
        title=title or path.stem,
        author=author_clean or None,
        extraction_method="python_docx",
        sections=tuple(sections),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _extract_xlsx(path: Path) -> ExtractedDocument:
    try:
        from openpyxl import load_workbook
    except ImportError as exc:
        raise KnowledgeExtractionError(
            "openpyxl is not installed; install 'openpyxl' to extract XLSX workbooks."
        ) from exc

    try:
        workbook = load_workbook(filename=str(path), read_only=True, data_only=True)
    except Exception as exc:
        raise KnowledgeExtractionError(f"Failed to read XLSX '{path.name}': {exc}") from exc

    sections: list[DocumentSection] = []
    warnings: list[str] = []
    sheet_names: list[str] = list(workbook.sheetnames)
    props = getattr(workbook, "properties", None)
    raw_title = (getattr(props, "title", None) or "").strip() if props is not None else ""
    raw_author = (getattr(props, "creator", None) or "").strip() if props is not None else ""
    title, _ = sanitize_document_text(raw_title or path.stem, max_chars=240)
    author_clean, _ = sanitize_document_text(raw_author, max_chars=200)

    try:
        for sheet_name in sheet_names:
            ws = workbook[sheet_name]
            non_empty_rows: list[tuple[int, list[str]]] = []
            for row_idx, row in enumerate(ws.iter_rows(values_only=True), start=1):
                values = ["" if cell is None else str(cell).strip() for cell in row]
                if any(values):
                    non_empty_rows.append((row_idx, values))
                if len(non_empty_rows) >= 2000:
                    warnings.append(f"xlsx_sheet_{sheet_name}_row_limit_reached")
                    break

            if not non_empty_rows:
                continue

            headers = non_empty_rows[0][1]
            data_rows = non_empty_rows[1:] if len(non_empty_rows) > 1 else []
            if not data_rows:
                text, sec_warnings = sanitize_document_text(
                    f"Sheet {sheet_name} columns: " + " | ".join(h for h in headers if h)
                )
                if text:
                    warnings.extend(sec_warnings)
                    sections.append(
                        DocumentSection(
                            text=text,
                            locator=ChunkLocator(
                                sheet_name=sheet_name,
                                row_start=non_empty_rows[0][0],
                                row_end=non_empty_rows[0][0],
                                extraction_method="openpyxl",
                            ),
                            warnings=sec_warnings,
                        )
                    )
                continue

            batch_size = 20
            for idx in range(0, len(data_rows), batch_size):
                batch = data_rows[idx : idx + batch_size]
                lines_out = [
                    f"Sheet: {sheet_name}",
                    "Columns: " + " | ".join(h for h in headers if h),
                ]
                for orig_row_num, row_vals in batch:
                    pairs = []
                    for c_idx, cell_val in enumerate(row_vals):
                        if not cell_val:
                            continue
                        col_label = (
                            headers[c_idx]
                            if c_idx < len(headers) and headers[c_idx]
                            else f"col_{c_idx + 1}"
                        )
                        pairs.append(f"{col_label}={cell_val}")
                    if pairs:
                        lines_out.append(f"Row {orig_row_num}: " + "; ".join(pairs))
                text, sec_warnings = sanitize_document_text("\n".join(lines_out))
                if not text:
                    continue
                warnings.extend(sec_warnings)
                sections.append(
                    DocumentSection(
                        text=text,
                        locator=ChunkLocator(
                            sheet_name=sheet_name,
                            row_start=batch[0][0],
                            row_end=batch[-1][0],
                            extraction_method="openpyxl",
                        ),
                        warnings=sec_warnings,
                    )
                )
    finally:
        workbook.close()

    return ExtractedDocument(
        title=title or path.stem,
        author=author_clean or None,
        sheet_names=tuple(sheet_names),
        extraction_method="openpyxl",
        sections=tuple(sections),
        warnings=tuple(dict.fromkeys(warnings)),
    )


def _read_image_dimensions(path: Path) -> tuple[int, int] | None:
    """Parse PNG, JPEG, BMP, or WEBP image dimensions safely without heavy dependencies."""
    try:
        with path.open("rb") as img_fh:
            header = img_fh.read(65_536)
    except OSError:
        return None

    # PNG: 8-byte signature + IHDR chunk (width, height at bytes 16..24)
    if len(header) >= 24 and header[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", header[16:24])
        return (w, h) if w > 0 and h > 0 else None

    # BMP: 'BM' + DIB header width/height at 18..26
    if len(header) >= 26 and header[:2] == b"BM":
        w, h = struct.unpack("<ii", header[18:26])
        return (abs(w), abs(h)) if w != 0 and h != 0 else None

    # JPEG: scan SOF0/SOF2 markers
    if len(header) >= 4 and header[:2] == b"\xff\xd8":
        pos = 2
        while pos + 4 < len(header):
            if header[pos] != 0xFF:
                pos += 1
                continue
            marker = header[pos + 1]
            if marker in (0xC0, 0xC1, 0xC2) and pos + 9 < len(header):
                h, w = struct.unpack(">HH", header[pos + 5 : pos + 9])
                return (w, h) if w > 0 and h > 0 else None
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                pos += 2
                continue
            seg_len = struct.unpack(">H", header[pos + 2 : pos + 4])[0]
            if seg_len < 2:
                break
            pos += 2 + seg_len

    # WEBP (VP8X)
    if len(header) >= 30 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        if header[12:16] == b"VP8X":
            w = 1 + int.from_bytes(header[24:27], "little")
            h = 1 + int.from_bytes(header[27:30], "little")
            return (w, h)
    return None


async def _extract_image(
    path: Path,
    image_extractor: ImageTextExtractor | None = None,
) -> ExtractedDocument:
    dims = await asyncio.to_thread(_read_image_dimensions, path)
    dim_label = f"{dims[0]}x{dims[1]}" if dims else "unknown"
    width, height = dims if dims else (None, None)

    warnings: list[str] = []
    extracted_text: str | None = None
    method = "image_metadata_only"

    if image_extractor is not None:
        try:
            result = await image_extractor.extract_image_text(path, width=width, height=height)
            if result is not None:
                extracted_text, method = result
        except Exception:
            warnings.append("image_vision_extraction_failed")

    if extracted_text:
        text, sec_warnings = sanitize_document_text(extracted_text)
        warnings.extend(sec_warnings)
    else:
        warnings.append("ocr_or_vision_unavailable")
        text = f"Image file '{path.name}' ({dim_label}). No OCR or vision text extracted."
        sec_warnings = ()

    return ExtractedDocument(
        title=path.name,
        extraction_method=method,
        sections=(
            DocumentSection(
                text=text,
                locator=ChunkLocator(
                    image_dimensions=dim_label,
                    extraction_method=method,
                ),
                warnings=sec_warnings,
            ),
        ),
        warnings=tuple(dict.fromkeys(warnings)),
    )


async def extract_document(
    path: Path,
    format_kind: DocumentFormat,
    *,
    image_extractor: ImageTextExtractor | None = None,
) -> ExtractedDocument:
    """Extract sanitized, location-aware sections from a validated personal document."""
    if format_kind is DocumentFormat.IMAGE:
        return await _extract_image(path, image_extractor=image_extractor)

    dispatch = {
        DocumentFormat.TXT: _extract_txt,
        DocumentFormat.MARKDOWN: _extract_markdown,
        DocumentFormat.CSV: _extract_csv,
        DocumentFormat.JSON: _extract_json,
        DocumentFormat.PYTHON: _extract_python,
        DocumentFormat.CODE: _extract_code,
        DocumentFormat.PDF: _extract_pdf,
        DocumentFormat.DOCX: _extract_docx,
        DocumentFormat.XLSX: _extract_xlsx,
    }
    extractor = dispatch.get(format_kind)
    if extractor is None:
        raise KnowledgeExtractionError(f"Unsupported document format: {format_kind}")
    return await asyncio.to_thread(extractor, path)


def _try_markitdown_extract(file_path: Path) -> str | None:
    """Optional base MarkItDown extraction with automatic fallback to existing logic."""
    try:
        from aura.knowledge.markitdown_extractor import extract_markdown_with_markitdown
    except ImportError:
        return None
    extracted = extract_markdown_with_markitdown(file_path)
    return extracted.markdown if extracted is not None else None
