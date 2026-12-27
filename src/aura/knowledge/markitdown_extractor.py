"""Authorized base Microsoft MarkItDown adapter for AURA KnowledgeService."""

from __future__ import annotations

import zipfile
from dataclasses import dataclass
from pathlib import Path

from aura.security.external_intake import (
    AuthorizedExternalRegistry,
    ExternalLicenseStatus,
    ExternalRiskTier,
    ExternalSourceManifest,
    fence_external_observation,
)

MARKITDOWN_SOURCE_ID = "markitdown_base"
SUPPORTED_MARKITDOWN_EXTENSIONS: frozenset[str] = frozenset(
    {".html", ".htm", ".csv", ".json", ".xml", ".epub", ".docx", ".pptx", ".xlsx"}
)
ZIP_CONTAINER_EXTENSIONS: frozenset[str] = frozenset({".epub", ".docx", ".pptx", ".xlsx"})


def _is_valid_zip_container(path: Path) -> bool:
    """Verify ZIP magic bytes and structure to block spoofed Office/EPUB files."""
    try:
        with path.open("rb") as handle:
            magic = handle.read(4)
    except OSError:
        return False
    if magic not in (b"PK\x03\x04", b"PK\x05\x06"):
        return False
    return zipfile.is_zipfile(path)


def default_markitdown_manifest() -> ExternalSourceManifest:
    """Return authorization manifest for base MarkItDown (MIT, OCR extras excluded)."""
    return ExternalSourceManifest(
        source_id=MARKITDOWN_SOURCE_ID,
        display_name="Microsoft MarkItDown (Base)",
        upstream_url="https://github.com/microsoft/markitdown",
        license_status=ExternalLicenseStatus.MIT,
        risk_tier=ExternalRiskTier.READ_ONLY,
        requires_approval_for_writes=True,
        allowed_scopes=("approved_directories:read",),
        pinned_version="0.1.10",
        package_names=("markitdown",),
        telemetry_disabled=True,
        notes="Base converter only; plugins and OCR extras disabled.",
    )


@dataclass(frozen=True, slots=True)
class ExtractedMarkdownResult:
    """Normalized extraction output prior to chunking or fencing."""

    path: Path
    markdown: str
    converter_used: str
    truncated: bool = False


def extract_markdown_with_markitdown(
    path: Path,
    *,
    max_chars: int = 120_000,
    registry: AuthorizedExternalRegistry | None = None,
) -> ExtractedMarkdownResult | None:
    """Convert a local approved document to Markdown using base MarkItDown."""
    resolved = path.resolve()
    if not resolved.is_file():
        return None
    suffix = resolved.suffix.lower()
    if suffix not in SUPPORTED_MARKITDOWN_EXTENSIONS:
        return None
    if suffix in ZIP_CONTAINER_EXTENSIONS and not _is_valid_zip_container(resolved):
        return None
    if registry is not None and not registry.is_authorized(MARKITDOWN_SOURCE_ID):
        return None

    try:
        from markitdown import MarkItDown  # type: ignore[import-not-found]
    except ImportError:
        return None

    try:
        converter = MarkItDown(enable_plugins=False)
        if hasattr(converter, "convert_local"):
            result = converter.convert_local(str(resolved))
        else:
            result = converter.convert(str(resolved))
    except Exception:
        return None

    raw_md = str(getattr(result, "markdown", "") or "").replace("\r\n", "\n").strip()
    if not raw_md:
        return None

    truncated = False
    if len(raw_md) > max_chars:
        raw_md = raw_md[:max_chars].rstrip() + "\n...[truncated]"
        truncated = True

    return ExtractedMarkdownResult(
        path=resolved,
        markdown=raw_md,
        converter_used=MARKITDOWN_SOURCE_ID,
        truncated=truncated,
    )


def fence_extracted_document(result: ExtractedMarkdownResult, *, max_chars: int = 8000) -> str:
    """Wrap extracted Markdown in <untrusted_observation> before prompt injection."""
    return fence_external_observation(
        MARKITDOWN_SOURCE_ID,
        f"file={result.path.name}\n{result.markdown}",
        max_chars=max_chars,
    )
