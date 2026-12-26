"""Automated license audit for AURA AI dependencies (fails on GPL/AGPL or blocked packages)."""

from __future__ import annotations

import importlib.metadata as importlib_metadata
import sys
from dataclasses import dataclass

BLOCKED_PACKAGES: frozenset[str] = frozenset(
    {
        "pymupdf",
        "fitz",
        "skyvern",
        "n8n",
    }
)

BLOCKED_LICENSE_MARKERS: tuple[str, ...] = (
    "agpl",
    "affero",
    "gnu general public license",
    "gpl-2",
    "gpl-3",
    "gplv2",
    "gplv3",
    "sustainable use license",
)

# Known safe dual-licensed or LGPL runtime bindings explicitly approved for AURA AI.
EXPLICIT_ALLOWLIST: frozenset[str] = frozenset(
    {
        "pyside6",
        "pyside6-addons",
        "pyside6-essentials",
        "pyside6-pdf",
        "pyside6-webengine",
        "shiboken6",
        "certifi",
        "chardet",
        "charset-normalizer",
    }
)


@dataclass(frozen=True, slots=True)
class LicenseViolation:
    """Single dependency policy finding emitted by the license audit."""

    package: str
    version: str
    reason: str


def _extract_license_text(dist: importlib_metadata.Distribution) -> str:
    meta = dist.metadata
    parts: list[str] = []
    for key in ("License", "License-Expression"):
        val = meta.get(key)
        if val:
            parts.append(val)
    for classifier in meta.get_all("Classifier") or ():
        if classifier.startswith("License ::"):
            parts.append(classifier)
    return " | ".join(parts)


def audit_installed_distributions() -> list[LicenseViolation]:
    """Scan installed packages in the active venv for blocked names or copyleft licenses."""
    violations: list[LicenseViolation] = []
    seen: set[str] = set()
    for dist in importlib_metadata.distributions():
        raw_name = (dist.metadata.get("Name") or "").strip()
        if not raw_name:
            continue
        norm = raw_name.lower().replace("_", "-")
        if norm in seen:
            continue
        seen.add(norm)
        version = dist.version or "unknown"

        if norm in BLOCKED_PACKAGES:
            violations.append(
                LicenseViolation(
                    package=raw_name,
                    version=version,
                    reason="Package is explicitly blocked by AURA external intake policy.",
                )
            )
            continue

        if norm in EXPLICIT_ALLOWLIST:
            continue

        lic_text = _extract_license_text(dist).lower()
        if not lic_text:
            continue
        # Allow LGPL when no strict GPL/AGPL-only marker is present.
        scrubbed = lic_text.replace("lesser general public license", "").replace("lgpl", "")
        for marker in BLOCKED_LICENSE_MARKERS:
            if marker in scrubbed:
                violations.append(
                    LicenseViolation(
                        package=raw_name,
                        version=version,
                        reason=f"Disallowed license marker '{marker}' in metadata.",
                    )
                )
                break
    return sorted(violations, key=lambda v: v.package.lower())


def main() -> int:
    violations = audit_installed_distributions()
    if violations:
        print("AURA LICENSE AUDIT FAILED:", file=sys.stderr)
        for v in violations:
            print(f"  - {v.package}=={v.version}: {v.reason}", file=sys.stderr)
        return 1
    print("AURA LICENSE AUDIT PASSED: 0 blocked packages or disallowed copyleft licenses.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
