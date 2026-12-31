"""Privacy-aware image inspection, magic-byte validation, and boundary enforcement."""

from __future__ import annotations

import hashlib
import struct
import uuid
from collections.abc import Sequence
from pathlib import Path

from aura.multimodal.contracts import (
    ImageInputRecord,
    ImagePrivacyLevel,
    ImageSourceKind,
    MultimodalConfig,
    ProviderLocality,
)
from aura.tools.path_security import normalize_approved_roots, resolve_approved_path

_SENSITIVE_WINDOW_MARKERS = (
    "password",
    "1password",
    "bitwarden",
    "keepass",
    "keychain",
    "credential",
    "incognito",
    "inprivate",
    "bank",
    "wallet",
    "authenticator",
    ".env",
    "secret",
)


class MultimodalPrivacyError(PermissionError):
    """Raised when a visual input or routing choice violates privacy or scope rules."""


class MultimodalInputError(ValueError):
    """Raised when an image payload is malformed, unsupported, or exceeds bounds."""


def detect_mime_and_dimensions(data: bytes) -> tuple[str, int | None, int | None]:
    """Identify image MIME type and pixel dimensions from binary magic bytes."""
    if len(data) < 12:
        raise MultimodalInputError("Image payload is too small to be a valid image.")

    if data[:8] == b"\x89PNG\r\n\x1a\n":
        width = height = None
        if len(data) >= 24 and data[12:16] == b"IHDR":
            width, height = struct.unpack(">II", data[16:24])
        return "image/png", width, height

    if data[:2] == b"\xff\xd8":
        width, height = _parse_jpeg_dimensions(data)
        return "image/jpeg", width, height

    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", None, None

    if data[:2] == b"BM" and len(data) >= 26:
        width, raw_height = struct.unpack("<ii", data[18:26])
        return "image/bmp", abs(width) or None, abs(raw_height) or None

    raise MultimodalInputError("Unsupported image format. Allowed formats: PNG, JPEG, WEBP, BMP.")


def _parse_jpeg_dimensions(data: bytes) -> tuple[int | None, int | None]:
    """Parse width and height from JPEG SOF markers when present."""
    pos = 2
    n = len(data)
    while pos + 4 <= n:
        if data[pos] != 0xFF:
            break
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            break
        marker = data[pos]
        pos += 1
        if marker in (0xD8, 0xD9):
            continue
        if pos + 2 > n:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            break
        if marker in (0xC0, 0xC1, 0xC2) and pos + 7 <= n:
            height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
            return width or None, height or None
        pos += seg_len
    return None, None


def classify_image_privacy(
    source_kind: ImageSourceKind,
    *,
    source_label: str = "",
    window_title: str | None = None,
    requested_level: ImagePrivacyLevel | None = None,
) -> ImagePrivacyLevel:
    """Assign conservative privacy classification based on source and window/file markers."""
    haystack = f"{source_label} {window_title or ''}".lower()
    if any(marker in haystack for marker in _SENSITIVE_WINDOW_MARKERS):
        return ImagePrivacyLevel.RESTRICTED
    if requested_level is not None:
        return requested_level
    if source_kind in (ImageSourceKind.SCREENSHOT, ImageSourceKind.APP_WINDOW):
        return ImagePrivacyLevel.SENSITIVE_SCREEN
    return ImagePrivacyLevel.PERSONAL


def validate_image_bytes(
    data: bytes,
    *,
    source_kind: ImageSourceKind,
    config: MultimodalConfig,
    source_label: str = "",
    page_number: int | None = None,
    window_title: str | None = None,
    authorized: bool = True,
    privacy_level: ImagePrivacyLevel | None = None,
) -> ImageInputRecord:
    """Validate raw image bytes against format, size, dimension, and authorization bounds."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise MultimodalInputError("Image bytes must be non-empty.")
    raw = bytes(data)
    if len(raw) > config.max_image_bytes:
        raise MultimodalInputError(
            f"Image size {len(raw)} bytes exceeds max_image_bytes ({config.max_image_bytes})."
        )

    mime_type, width, height = detect_mime_and_dimensions(raw)
    if width is not None and width > config.max_image_dimension:
        raise MultimodalInputError(
            f"Image width {width}px exceeds max_image_dimension ({config.max_image_dimension}px)."
        )
    if height is not None and height > config.max_image_dimension:
        raise MultimodalInputError(
            f"Image height {height}px exceeds max_image_dimension ({config.max_image_dimension}px)."
        )

    if (
        source_kind in (ImageSourceKind.SCREENSHOT, ImageSourceKind.APP_WINDOW)
        and config.require_screenshot_authorization
        and not authorized
    ):
        raise MultimodalPrivacyError(
            "Screenshot/window capture requires explicit user authorization."
        )

    level = classify_image_privacy(
        source_kind,
        source_label=source_label,
        window_title=window_title,
        requested_level=privacy_level,
    )
    digest = hashlib.sha256(raw).hexdigest()
    return ImageInputRecord(
        image_id=f"img-{uuid.uuid4().hex[:12]}",
        source_kind=source_kind,
        mime_type=mime_type,
        size_bytes=len(raw),
        width=width,
        height=height,
        sha256_digest=digest,
        privacy_level=level,
        source_label=source_label[:512],
        page_number=page_number,
        window_title=window_title[:256] if window_title else None,
        authorized=authorized,
    )


def load_approved_image_file(
    raw_path: str | Path,
    *,
    approved_directories: Sequence[Path],
    config: MultimodalConfig,
    source_kind: ImageSourceKind = ImageSourceKind.LOCAL_FILE,
    privacy_level: ImagePrivacyLevel | None = None,
) -> tuple[ImageInputRecord, bytes]:
    """Load an image file strictly confined to approved directories."""
    roots = normalize_approved_roots(approved_directories)
    if not roots:
        raise MultimodalPrivacyError(
            "No approved directories configured; local image file access is denied by default."
        )
    resolved = resolve_approved_path(str(raw_path), roots, must_exist=True)
    if not resolved.is_file():
        raise MultimodalInputError(f"Path is not a file: {resolved.name}")
    file_size = resolved.stat().st_size
    if file_size <= 0:
        raise MultimodalInputError("Image bytes must be non-empty.")
    if file_size > config.max_image_bytes:
        raise MultimodalInputError(
            f"Image size {file_size} bytes exceeds max_image_bytes ({config.max_image_bytes})."
        )
    raw = resolved.read_bytes()
    record = validate_image_bytes(
        raw,
        source_kind=source_kind,
        config=config,
        source_label=resolved.name,
        authorized=True,
        privacy_level=privacy_level,
    )
    return record, raw


def is_locality_allowed_for_image(
    locality: ProviderLocality,
    image: ImageInputRecord,
    config: MultimodalConfig,
    *,
    allow_cloud_override: bool = False,
) -> tuple[bool, str]:
    """Determine whether an image may be sent to a provider of the given locality."""
    if locality is ProviderLocality.LOCAL:
        return True, "Local vision provider permitted for all authorized inputs."

    if image.privacy_level is ImagePrivacyLevel.RESTRICTED:
        return (
            False,
            "Restricted image (sensitive window/credential context) is blocked from cloud vision.",
        )

    if not config.allow_cloud_vision and not allow_cloud_override:
        return False, "Cloud vision routing is disabled by default privacy settings."

    if (
        image.source_kind in (ImageSourceKind.SCREENSHOT, ImageSourceKind.APP_WINDOW)
        and not config.allow_cloud_for_screenshots
        and not allow_cloud_override
    ):
        return (
            False,
            "Screenshots and app windows require explicit cloud-screenshot opt-in.",
        )

    return True, "Cloud vision permitted by explicit configuration/override."
