"""Read-only filesystem tools strictly confined to approved directories."""

import asyncio
import fnmatch
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import Field, model_validator

from aura.tools.base import BaseTool

if TYPE_CHECKING:
    pass
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import (
    PathSecurityError,
    assert_not_secret_file,
    is_reparse_point_or_symlink,
    is_secret_file_path,
    iter_approved_files,
    normalize_approved_roots,
    resolve_approved_path,
)

_DEFAULT_TEXT_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".py",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".csv",
        ".rst",
        ".log",
    }
)


def _normalize_roots(approved_directories: Sequence[Path]) -> tuple[Path, ...]:
    return normalize_approved_roots(approved_directories)


def _resolve_approved_path(
    raw_path: str,
    roots: tuple[Path, ...],
) -> Path:
    return resolve_approved_path(raw_path, roots, must_exist=True)


def _parse_time_filter(raw: str) -> datetime:
    """Parse ISO date/datetime or relative tokens ('today', 'yesterday', '7d', '24h')."""
    text = raw.strip().lower()
    now = datetime.now(UTC)
    if text == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if text == "yesterday":
        return (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    if text.endswith("d") and text[:-1].isdigit():
        return now - timedelta(days=int(text[:-1]))
    if text.endswith("h") and text[:-1].isdigit():
        return now - timedelta(hours=int(text[:-1]))
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ToolExecutionError(
            f"Invalid time filter '{raw}'. Use YYYY-MM-DD, ISO datetime, 'today', 'yesterday', "
            "'7d', or '24h'."
        ) from exc
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class SearchFilesInput(StrictToolModel):
    """Strict input parameters for searching files inside approved directories."""

    query: str = Field(default="", max_length=200)
    directory: str | None = Field(default=None, max_length=500)
    max_results: int = Field(default=10, ge=1, le=50)
    include_content_matches: bool = True
    extension: str | None = Field(
        default=None,
        min_length=1,
        max_length=20,
        description="Optional file extension filter (e.g., '.pdf', 'py', '.docx').",
    )
    modified_after: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Include files modified on/after ISO date or relative ('today', '7d', '24h').",
    )
    modified_before: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Include files modified on/before ISO date or relative ('yesterday', '30d').",
    )
    accessed_after: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description="Include files last accessed on/after ISO date or relative ('7d').",
    )
    min_size_bytes: int | None = Field(default=None, ge=0)
    max_size_bytes: int | None = Field(default=None, ge=0)
    sort_by: Literal["relevance", "modified_desc", "accessed_desc", "size_desc"] = "relevance"

    @model_validator(mode="after")
    def require_query_or_filter(self) -> SearchFilesInput:
        has_filter = any(
            v is not None
            for v in (
                self.extension,
                self.modified_after,
                self.modified_before,
                self.accessed_after,
                self.min_size_bytes,
                self.max_size_bytes,
            )
        )
        if not self.query.strip() and not has_filter:
            raise ValueError(
                "Provide a non-empty 'query' or at least one filter "
                "(extension, modified_after, accessed_after, size bounds)."
            )
        return self


class FileSearchMatch(StrictToolModel):
    """One candidate file matched inside an approved directory."""

    path: str
    name: str
    size_bytes: int = Field(ge=0)
    matched_in: str
    snippet: str | None = None
    modified_utc: str | None = None
    accessed_utc: str | None = None


class SearchFilesOutput(StrictToolModel):
    """Structured search results returned by search_files."""

    query: str
    searched_roots: tuple[str, ...]
    matches: tuple[FileSearchMatch, ...]
    scanned_files: int = Field(ge=0)


class SearchFilesTool(BaseTool[SearchFilesInput, SearchFilesOutput]):
    """Search filenames, contents, extensions, and modified/accessed dates in approved dirs."""

    def __init__(
        self,
        approved_directories: Sequence[Path] = (),
        *,
        max_scanned_files: int = 1000,
        max_content_scan_bytes: int = 128 * 1024,
    ) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._max_scanned_files = max(10, max_scanned_files)
        self._max_content_scan_bytes = max(1024, max_content_scan_bytes)
        self._metadata = ToolMetadata(
            name="search_files",
            description=(
                "Search approved directories for files by filename, text content, extension, "
                "file size, or modified/accessed date (e.g., PDFs modified last week)."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=12.0,
            max_output_chars=16000,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SearchFilesInput]:
        return SearchFilesInput

    @property
    def output_model(self) -> type[SearchFilesOutput]:
        return SearchFilesOutput

    def _approved_root_paths(self) -> tuple[Path, ...]:
        """Return resolved approved directories for strict post-filter validation."""
        policy = getattr(self, "_policy_engine", None)
        cfg = getattr(policy, "config", None)
        raw_roots = getattr(cfg, "approved_directories", ()) or ()
        resolved: list[Path] = []
        for root in raw_roots:
            try:
                resolved.append(Path(root).resolve())
            except OSError:
                continue
        return tuple(resolved)

    @staticmethod
    def _is_within_approved_roots(candidate: Path, roots: tuple[Path, ...]) -> bool:
        """Fail closed if roots are empty or candidate escapes every approved root."""
        if not roots:
            return False
        try:
            target = candidate.resolve()
        except OSError:
            return False
        return any(target == root or target.is_relative_to(root) for root in roots)

    def _search_sync(self, params: SearchFilesInput) -> SearchFilesOutput:
        effective_roots = self._roots or self._approved_root_paths()
        if not effective_roots:
            raise ToolExecutionError("No approved directories are configured.")

        if params.directory is not None:
            target = _resolve_approved_path(params.directory, effective_roots)
            if not target.is_dir():
                raise ToolExecutionError(f"Directory '{params.directory}' does not exist.")
            search_roots = (target,)
        else:
            search_roots = effective_roots

        norm_ext = None
        if params.extension is not None:
            ext_clean = params.extension.strip().lower()
            norm_ext = ext_clean if ext_clean.startswith(".") else f".{ext_clean}"

        mod_after = _parse_time_filter(params.modified_after) if params.modified_after else None
        mod_before = _parse_time_filter(params.modified_before) if params.modified_before else None
        acc_after = _parse_time_filter(params.accessed_after) if params.accessed_after else None

        query_text = (params.query or "").strip()
        if (
            query_text
            and params.include_content_matches
            and params.sort_by == "relevance"
            and "*" not in query_text
            and "?" not in query_text
            and " " not in query_text
            and getattr(self, "_policy_engine", None) is not None
        ):
            ext_filter = (norm_ext,) if norm_ext else ()
            max_hits = int(params.max_results)
            from aura.security.external_intake import (
                AuthorizedExternalRegistry,
                fence_external_observation,
            )
            from aura.tools.ripgrep_search import run_ripgrep_search

            registry = getattr(self, "_external_registry", None)
            if not isinstance(registry, AuthorizedExternalRegistry):
                registry = None
            rg_hits = run_ripgrep_search(
                search_roots,
                query=query_text,
                extensions=ext_filter,
                max_results=max_hits,
                registry=registry,
            )
            if rg_hits:
                rg_matches: list[FileSearchMatch] = []
                rg_seen: set[Path] = set()
                for hit in rg_hits:
                    try:
                        resolved_hit = resolve_approved_path(
                            hit.path,
                            search_roots,
                            must_exist=True,
                        )
                    except PathSecurityError:
                        continue
                    if is_secret_file_path(resolved_hit):
                        continue
                    if resolved_hit in rg_seen or not resolved_hit.is_file():
                        continue
                    if norm_ext is not None and resolved_hit.suffix.lower() != norm_ext:
                        continue
                    try:
                        st = resolved_hit.stat()
                    except OSError:
                        continue
                    size_bytes = int(st.st_size)
                    if params.min_size_bytes is not None and size_bytes < params.min_size_bytes:
                        continue
                    if params.max_size_bytes is not None and size_bytes > params.max_size_bytes:
                        continue
                    mod_dt = datetime.fromtimestamp(st.st_mtime, tz=UTC)
                    acc_dt = datetime.fromtimestamp(st.st_atime, tz=UTC)
                    if mod_after is not None and mod_dt < mod_after:
                        continue
                    if mod_before is not None and mod_dt > mod_before:
                        continue
                    if acc_after is not None and acc_dt < acc_after:
                        continue
                    rg_seen.add(resolved_hit)
                    _ = fence_external_observation("ripgrep_local", hit.snippet)
                    rg_matches.append(
                        FileSearchMatch(
                            path=str(resolved_hit),
                            name=resolved_hit.name,
                            size_bytes=size_bytes,
                            matched_in="content",
                            snippet=hit.snippet,
                            modified_utc=mod_dt.isoformat(),
                            accessed_utc=acc_dt.isoformat(),
                        )
                    )
                    if len(rg_matches) >= max_hits:
                        break
                if rg_matches:
                    return SearchFilesOutput(
                        query=params.query,
                        searched_roots=tuple(str(r) for r in search_roots),
                        matches=tuple(rg_matches),
                        scanned_files=len(rg_seen),
                    )

        tokens = [tok for tok in params.query.lower().split() if tok]
        candidates: list[tuple[float, float, int, FileSearchMatch]] = []
        scanned_files = 0
        seen_paths: set[Path] = set()

        for root in search_roots:
            if not root.exists() or not root.is_dir() or is_reparse_point_or_symlink(root):
                continue
            for resolved in iter_approved_files(root):
                if scanned_files >= self._max_scanned_files:
                    break
                if is_secret_file_path(resolved):
                    continue
                if resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                scanned_files += 1

                if norm_ext is not None and resolved.suffix.lower() != norm_ext:
                    continue

                try:
                    st = resolved.stat()
                except OSError:
                    continue

                size_bytes = int(st.st_size)
                if params.min_size_bytes is not None and size_bytes < params.min_size_bytes:
                    continue
                if params.max_size_bytes is not None and size_bytes > params.max_size_bytes:
                    continue

                mod_dt = datetime.fromtimestamp(st.st_mtime, tz=UTC)
                acc_dt = datetime.fromtimestamp(st.st_atime, tz=UTC)
                if mod_after is not None and mod_dt < mod_after:
                    continue
                if mod_before is not None and mod_dt > mod_before:
                    continue
                if acc_after is not None and acc_dt < acc_after:
                    continue

                content_snippet: str | None = None
                if not tokens:
                    matched_in = "metadata"
                else:
                    rel_lower = resolved.relative_to(root).as_posix().lower()
                    name_lower = resolved.name.lower()
                    name_hit = all(
                        (
                            fnmatch.fnmatch(name_lower, tok) or fnmatch.fnmatch(rel_lower, tok)
                            if ("*" in tok or "?" in tok)
                            else tok in rel_lower
                        )
                        for tok in tokens
                    )
                    content_hit = False

                    if (
                        params.include_content_matches
                        and resolved.suffix.lower() in _DEFAULT_TEXT_EXTENSIONS
                        and size_bytes <= self._max_content_scan_bytes
                    ):
                        try:
                            text = resolved.read_text(encoding="utf-8")
                        except OSError, UnicodeDecodeError:
                            text = ""
                        lower_text = text.lower()
                        if text and all(tok in lower_text for tok in tokens):
                            content_hit = True
                            pos = lower_text.find(tokens[0])
                            start = max(0, pos - 40)
                            end = min(len(text), pos + 120)
                            content_snippet = " ".join(text[start:end].split())

                    if not (name_hit or content_hit):
                        continue
                    if name_hit and content_hit:
                        matched_in = "filename_and_content"
                    elif name_hit:
                        matched_in = "filename"
                    else:
                        matched_in = "content"

                candidates.append(
                    (
                        float(st.st_mtime),
                        float(st.st_atime),
                        size_bytes,
                        FileSearchMatch(
                            path=str(resolved),
                            name=resolved.name,
                            size_bytes=size_bytes,
                            matched_in=matched_in,
                            snippet=content_snippet,
                            modified_utc=mod_dt.isoformat(),
                            accessed_utc=acc_dt.isoformat(),
                        ),
                    )
                )
                if params.sort_by == "relevance" and len(candidates) >= params.max_results:
                    break
            if (
                params.sort_by == "relevance" and len(candidates) >= params.max_results
            ) or scanned_files >= self._max_scanned_files:
                break

        if params.sort_by == "modified_desc":
            candidates.sort(key=lambda item: item[0], reverse=True)
        elif params.sort_by == "accessed_desc":
            candidates.sort(key=lambda item: item[1], reverse=True)
        elif params.sort_by == "size_desc":
            candidates.sort(key=lambda item: item[2], reverse=True)

        matches = tuple(item[3] for item in candidates[: params.max_results])
        return SearchFilesOutput(
            query=params.query,
            searched_roots=tuple(str(r) for r in search_roots),
            matches=matches,
            scanned_files=scanned_files,
        )

    async def execute(self, params: SearchFilesInput) -> SearchFilesOutput:
        return await asyncio.to_thread(self._search_sync, params)


class ReadTextFileInput(StrictToolModel):
    """Strict input parameters for reading a UTF-8 text file inside approved roots."""

    path: str = Field(min_length=1, max_length=600)
    max_chars: int = Field(default=8000, ge=64, le=50000)


class ReadTextFileOutput(StrictToolModel):
    """Structured content returned by read_text_file."""

    path: str
    content: str
    truncated: bool = False
    size_bytes: int = Field(ge=0)


class ReadTextFileTool(BaseTool[ReadTextFileInput, ReadTextFileOutput]):
    """Read a UTF-8 text file strictly inside configured approved directories."""

    def __init__(
        self,
        approved_directories: Sequence[Path] = (),
        *,
        max_file_bytes: int = 256 * 1024,
    ) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._max_file_bytes = max(1024, max_file_bytes)
        self._metadata = ToolMetadata(
            name="read_text_file",
            description="Read UTF-8 text content from a file inside approved directories.",
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
            max_output_chars=24000,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ReadTextFileInput]:
        return ReadTextFileInput

    @property
    def output_model(self) -> type[ReadTextFileOutput]:
        return ReadTextFileOutput

    def _read_sync(self, params: ReadTextFileInput) -> ReadTextFileOutput:
        resolved = _resolve_approved_path(params.path, self._roots)
        if is_reparse_point_or_symlink(resolved):
            raise PathSecurityError(
                f"Path '{params.path}' resolves through a symbolic link or reparse point."
            )
        assert_not_secret_file(resolved, label="File")
        if not resolved.is_file():
            raise ToolExecutionError(f"File '{params.path}' does not exist.")

        size_bytes = resolved.stat().st_size
        if size_bytes > self._max_file_bytes:
            raise ToolExecutionError(
                f"File '{resolved.name}' ({size_bytes} bytes) exceeds maximum allowed "
                f"read size ({self._max_file_bytes} bytes)."
            )

        raw = resolved.read_bytes()
        if b"\x00" in raw:
            raise ToolExecutionError(
                f"File '{resolved.name}' appears to be binary and cannot be read as text."
            )

        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ToolExecutionError(f"File '{resolved.name}' is not valid UTF-8 text.") from exc

        truncated = len(text) > params.max_chars
        content = text[: params.max_chars] if truncated else text
        return ReadTextFileOutput(
            path=str(resolved),
            content=content,
            truncated=truncated,
            size_bytes=size_bytes,
        )

    async def execute(self, params: ReadTextFileInput) -> ReadTextFileOutput:
        return await asyncio.to_thread(self._read_sync, params)
