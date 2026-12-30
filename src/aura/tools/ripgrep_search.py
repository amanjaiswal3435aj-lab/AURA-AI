"""Authorized ripgrep subprocess helper for SearchFilesTool with safe fallback."""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from aura.security.external_intake import (
    AuthorizedExternalRegistry,
    ExternalLicenseStatus,
    ExternalRiskTier,
    ExternalSourceManifest,
)
from aura.tools.path_security import (
    SECRET_FILE_RIPGREP_EXCLUDE_GLOBS,
    is_reparse_point_or_symlink,
    is_secret_file_path,
)

RIPGREP_SOURCE_ID = "ripgrep_local"


def default_ripgrep_manifest() -> ExternalSourceManifest:
    """Return the authorization manifest for local ripgrep (MIT / Unlicense)."""
    return ExternalSourceManifest(
        source_id=RIPGREP_SOURCE_ID,
        display_name="ripgrep Search Engine",
        upstream_url="https://github.com/BurntSushi/ripgrep",
        license_status=ExternalLicenseStatus.MIT,
        risk_tier=ExternalRiskTier.READ_ONLY,
        requires_approval_for_writes=True,
        allowed_scopes=("approved_directories:read",),
        pinned_version="14.1.1",
        package_names=("ripgrep",),
        telemetry_disabled=True,
        notes="Local read-only regex/text search; falls back to Python walker.",
    )


@dataclass(frozen=True, slots=True)
class RipgrepHit:
    """Normalized match record before SearchFilesTool maps to FileSearchMatch."""

    path: Path
    line_number: int | None
    snippet: str


def find_ripgrep_executable() -> str | None:
    """Return the resolved rg executable path, or None if unavailable."""
    return shutil.which("rg")


def run_ripgrep_search(
    roots: tuple[Path, ...],
    *,
    query: str,
    extensions: tuple[str, ...] = (),
    max_results: int = 50,
    timeout_seconds: float = 5.0,
    registry: AuthorizedExternalRegistry | None = None,
    rg_executable: str | None = None,
) -> list[RipgrepHit] | None:
    """Execute ripgrep across approved roots; return None to trigger fallback."""
    if not roots or not query.strip():
        return None
    if registry is not None and not registry.is_authorized(RIPGREP_SOURCE_ID):
        return None

    exe = rg_executable or find_ripgrep_executable()
    if not exe:
        return None

    cmd: list[str] = [
        exe,
        "--json",
        "--no-config",
        "--no-follow",
        "--smart-case",
        "--max-count",
        str(max(1, min(max_results, 500))),
    ]
    for exclude_glob in SECRET_FILE_RIPGREP_EXCLUDE_GLOBS:
        cmd.extend(["--glob", exclude_glob])
    for ext in extensions:
        clean_ext = ext.lstrip(".").strip()
        if clean_ext:
            cmd.extend(["--glob", f"*.{clean_ext}"])

    cmd.extend(["--", query, *(str(r) for r in roots)])

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=timeout_seconds,
            check=False,
        )
    except OSError, subprocess.TimeoutExpired:
        return None

    # ripgrep exit codes: 0 = matches found, 1 = no matches, 2+ = error
    if proc.returncode not in (0, 1):
        return None

    hits: list[RipgrepHit] = []
    for line in proc.stdout.splitlines():
        if len(hits) >= max_results:
            break
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if payload.get("type") != "match":
            continue
        data = payload.get("data") or {}
        raw_path = ((data.get("path") or {}).get("text")) or ""
        if not raw_path:
            continue
        hit_path = Path(raw_path)
        if is_secret_file_path(hit_path):
            continue
        if is_reparse_point_or_symlink(hit_path, fail_closed=True):
            continue
        line_text = (((data.get("lines") or {}).get("text")) or "").rstrip("\r\n")
        hits.append(
            RipgrepHit(
                path=hit_path,
                line_number=data.get("line_number"),
                snippet=line_text[:240],
            )
        )
    return hits
