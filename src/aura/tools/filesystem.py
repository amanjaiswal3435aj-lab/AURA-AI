"""Read-only filesystem tools strictly confined to approved directories."""

import asyncio
from collections.abc import Sequence
from pathlib import Path

from pydantic import Field

from aura.tools.base import BaseTool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError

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
    roots: list[Path] = []
    seen: set[Path] = set()
    for raw in approved_directories:
        resolved = raw.expanduser().resolve()
        if resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return tuple(roots)


def _resolve_approved_path(
    raw_path: str,
    roots: tuple[Path, ...],
) -> Path:
    if not roots:
        raise ToolExecutionError("No approved directories are configured.")

    candidate = Path(raw_path).expanduser()
    if candidate.is_absolute():
        resolved = candidate.resolve()
        if any(resolved.is_relative_to(root) for root in roots):
            return resolved
        raise ToolExecutionError(f"Path '{raw_path}' is outside approved directories.")

    if ".." in candidate.parts:
        raise ToolExecutionError(f"Path '{raw_path}' must not contain parent traversal.")

    for root in roots:
        resolved = (root / candidate).resolve()
        if resolved.is_relative_to(root) and resolved.exists():
            return resolved

    raise ToolExecutionError(f"Path '{raw_path}' was not found inside approved directories.")


class SearchFilesInput(StrictToolModel):
    """Strict input parameters for searching files inside approved directories."""

    query: str = Field(min_length=1, max_length=200)
    directory: str | None = Field(default=None, max_length=500)
    max_results: int = Field(default=10, ge=1, le=50)
    include_content_matches: bool = True


class FileSearchMatch(StrictToolModel):
    """One candidate file matched inside an approved directory."""

    path: str
    name: str
    size_bytes: int = Field(ge=0)
    matched_in: str
    snippet: str | None = None


class SearchFilesOutput(StrictToolModel):
    """Structured search results returned by search_files."""

    query: str
    searched_roots: tuple[str, ...]
    matches: tuple[FileSearchMatch, ...]
    scanned_files: int = Field(ge=0)


class SearchFilesTool(BaseTool[SearchFilesInput, SearchFilesOutput]):
    """Search filenames and UTF-8 text contents inside approved directories."""

    def __init__(
        self,
        approved_directories: Sequence[Path] = (),
        *,
        max_scanned_files: int = 500,
        max_content_scan_bytes: int = 128 * 1024,
    ) -> None:
        self._roots = _normalize_roots(approved_directories)
        self._max_scanned_files = max(10, max_scanned_files)
        self._max_content_scan_bytes = max(1024, max_content_scan_bytes)
        self._metadata = ToolMetadata(
            name="search_files",
            description=(
                "Search approved directories for text files matching a query by "
                "filename or content."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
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

    def _search_sync(self, params: SearchFilesInput) -> SearchFilesOutput:
        if not self._roots:
            raise ToolExecutionError("No approved directories are configured.")

        if params.directory is not None:
            target = _resolve_approved_path(params.directory, self._roots)
            if not target.is_dir():
                raise ToolExecutionError(f"Directory '{params.directory}' does not exist.")
            search_roots = (target,)
        else:
            search_roots = self._roots

        tokens = [tok for tok in params.query.lower().split() if tok]
        matches: list[FileSearchMatch] = []
        scanned_files = 0
        seen_paths: set[Path] = set()

        for root in search_roots:
            if not root.exists() or not root.is_dir():
                continue
            for entry in sorted(root.rglob("*")):
                if scanned_files >= self._max_scanned_files:
                    break
                if not entry.is_file():
                    continue
                try:
                    resolved = entry.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(root) or resolved in seen_paths:
                    continue
                seen_paths.add(resolved)
                scanned_files += 1

                try:
                    size_bytes = resolved.stat().st_size
                except OSError:
                    continue

                rel_lower = resolved.relative_to(root).as_posix().lower()
                name_hit = all(tok in rel_lower for tok in tokens)
                content_snippet: str | None = None
                content_hit = False

                if (
                    params.include_content_matches
                    and resolved.suffix.lower() in _DEFAULT_TEXT_EXTENSIONS
                    and size_bytes <= self._max_content_scan_bytes
                ):
                    try:
                        text = resolved.read_text(encoding="utf-8")
                    except (OSError, UnicodeDecodeError):
                        text = ""
                    lower_text = text.lower()
                    if text and all(tok in lower_text for tok in tokens):
                        content_hit = True
                        pos = lower_text.find(tokens[0])
                        start = max(0, pos - 40)
                        end = min(len(text), pos + 120)
                        content_snippet = " ".join(text[start:end].split())

                if name_hit or content_hit:
                    if name_hit and content_hit:
                        matched_in = "filename_and_content"
                    elif name_hit:
                        matched_in = "filename"
                    else:
                        matched_in = "content"
                    matches.append(
                        FileSearchMatch(
                            path=str(resolved),
                            name=resolved.name,
                            size_bytes=size_bytes,
                            matched_in=matched_in,
                            snippet=content_snippet,
                        )
                    )
                    if len(matches) >= params.max_results:
                        break
            if len(matches) >= params.max_results or scanned_files >= self._max_scanned_files:
                break

        return SearchFilesOutput(
            query=params.query,
            searched_roots=tuple(str(r) for r in search_roots),
            matches=tuple(matches),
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
            raise ToolExecutionError(
                f"File '{resolved.name}' is not valid UTF-8 text."
            ) from exc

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
