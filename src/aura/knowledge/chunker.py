"""Structure-preserving chunking that keeps page, sheet, heading, and line locators attached."""

import math

from aura.knowledge.contracts import (
    DocumentChunk,
    ExtractedDocument,
)
from aura.knowledge.untrusted import compute_sha256_text


def _estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


def _split_text_with_overlap(
    text: str,
    *,
    max_chars: int,
    overlap_chars: int,
) -> list[tuple[str, int, int]]:
    """Split text into bounded windows preferring paragraph, newline, or sentence boundaries."""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= max_chars:
        return [(cleaned, 0, len(cleaned))]

    windows: list[tuple[str, int, int]] = []
    n = len(cleaned)
    start = 0

    while start < n:
        hard_end = min(n, start + max_chars)
        end = hard_end
        if hard_end < n:
            min_cut = start + max(max_chars // 2, 1)
            for sep in ("\n\n", "\n", ". ", "; ", " "):
                pos = cleaned.rfind(sep, min_cut, hard_end)
                if pos != -1:
                    end = pos + len(sep)
                    break

        piece = cleaned[start:end].strip()
        if piece:
            windows.append((piece, start, end))
        if end >= n:
            break
        next_start = max(start + 1, end - overlap_chars)
        if next_start <= start:
            next_start = end
        start = next_start

    return windows


def chunk_extracted_document(
    document_id: str,
    extracted: ExtractedDocument,
    *,
    max_chars: int = 1200,
    overlap_chars: int = 180,
) -> list[DocumentChunk]:
    """Convert an ExtractedDocument into ordered, citation-ready DocumentChunk objects."""
    chunks: list[DocumentChunk] = []
    chunk_index = 0

    for section in extracted.sections:
        windows = _split_text_with_overlap(
            section.text,
            max_chars=max_chars,
            overlap_chars=overlap_chars,
        )
        location_label = section.locator.format_label()
        for piece, char_start, char_end in windows:
            chunk_id = f"{document_id}:c{chunk_index:04d}"
            chunks.append(
                DocumentChunk(
                    chunk_id=chunk_id,
                    document_id=document_id,
                    chunk_index=chunk_index,
                    text=piece,
                    locator=section.locator,
                    location_label=location_label,
                    char_start=char_start,
                    char_end=char_end,
                    token_estimate=_estimate_tokens(piece),
                    content_sha256=compute_sha256_text(piece),
                )
            )
            chunk_index += 1

    return chunks
