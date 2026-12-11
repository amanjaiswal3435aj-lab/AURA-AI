"""Approved-boundary PDF page image extraction for Phase 14 multimodal analysis."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from aura.multimodal.contracts import (
    MultimodalConfig,
    VisionAnalysisResult,
)
from aura.multimodal.engine import MultimodalEngine
from aura.multimodal.privacy import (
    MultimodalInputError,
    MultimodalPrivacyError,
    detect_mime_and_dimensions,
)
from aura.tools.path_security import normalize_approved_roots, resolve_approved_path

logger = logging.getLogger(__name__)


def _extract_embedded_png_or_jpeg(raw_pdf: bytes) -> list[bytes]:
    """Scan a PDF binary for embedded PNG or JPEG image payloads as a zero-dep fallback."""
    found: list[bytes] = []

    png_sig = b"\x89PNG\r\n\x1a\n"
    iend_marker = b"IEND"
    pos = 0
    while True:
        idx = raw_pdf.find(png_sig, pos)
        if idx < 0:
            break
        end_idx = raw_pdf.find(iend_marker, idx + 8)
        if end_idx < 0 or end_idx + 8 > len(raw_pdf):
            break
        candidate = raw_pdf[idx : end_idx + 8]
        try:
            detect_mime_and_dimensions(candidate)
            found.append(candidate)
        except MultimodalInputError as exc:
            logger.debug("Skipping invalid embedded PNG candidate in PDF: %s", exc)
        pos = end_idx + 8

    pos = 0
    while True:
        idx = raw_pdf.find(b"\xff\xd8\xff", pos)
        if idx < 0:
            break
        end_idx = raw_pdf.find(b"\xff\xd9", idx + 3)
        if end_idx < 0:
            break
        candidate = raw_pdf[idx : end_idx + 2]
        if len(candidate) >= 16:
            found.append(candidate)
        pos = end_idx + 2

    return found


def extract_pdf_page_images(
    pdf_path: str | Path,
    page_number: int,
    *,
    approved_directories: Sequence[Path],
    config: MultimodalConfig,
) -> tuple[Path, list[bytes]]:
    """Extract raster images from one approved PDF page without leaving allowed roots."""
    if page_number < 1:
        raise MultimodalInputError("PDF page_number must be >= 1.")
    roots = normalize_approved_roots(approved_directories)
    if not roots:
        raise MultimodalPrivacyError(
            "No approved directories configured; PDF image extraction is denied by default."
        )
    resolved = resolve_approved_path(str(pdf_path), roots, must_exist=True)
    if resolved.suffix.lower() != ".pdf" or not resolved.is_file():
        raise MultimodalInputError(f"Expected a PDF file inside approved roots: {resolved.name}")

    images: list[bytes] = []
    try:
        from pypdf import PdfReader

        reader = PdfReader(str(resolved))
        if page_number > len(reader.pages):
            raise MultimodalInputError(
                f"Requested PDF page {page_number} exceeds total pages ({len(reader.pages)})."
            )
        page = reader.pages[page_number - 1]
        for img_obj in getattr(page, "images", ()):
            raw = getattr(img_obj, "data", b"")
            if isinstance(raw, (bytes, bytearray)) and 12 <= len(raw) <= config.max_image_bytes:
                try:
                    detect_mime_and_dimensions(bytes(raw))
                    images.append(bytes(raw))
                except MultimodalInputError:
                    continue
    except ImportError:
        logger.debug("pypdf not available; falling back to embedded PDF image scan.")
    except MultimodalInputError:
        raise
    except Exception:
        images = []

    if not images:
        raw_pdf = resolved.read_bytes()
        if not raw_pdf.startswith(b"%PDF-"):
            raise MultimodalInputError(f"File '{resolved.name}' does not have a valid PDF header.")
        for item in _extract_embedded_png_or_jpeg(raw_pdf):
            if len(item) <= config.max_image_bytes:
                images.append(item)

    if not images:
        raise MultimodalInputError(
            f"No extractable raster images found on page {page_number} of '{resolved.name}'."
        )
    return resolved, images


async def analyze_pdf_page_file(
    engine: MultimodalEngine,
    pdf_path: str | Path,
    page_number: int,
    *,
    prompt: str,
    approved_directories: Sequence[Path],
    prefer_local: bool = True,
    allow_cloud_override: bool = False,
) -> VisionAnalysisResult:
    """Extract the primary raster image from an approved PDF page and analyze it."""
    resolved, images = extract_pdf_page_images(
        pdf_path,
        page_number,
        approved_directories=approved_directories,
        config=engine.config,
    )
    return await engine.analyze_pdf_page_image(
        images[0],
        pdf_name=resolved.name,
        page_number=page_number,
        prompt=prompt,
        prefer_local=prefer_local,
        allow_cloud_override=allow_cloud_override,
    )
