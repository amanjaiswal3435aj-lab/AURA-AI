"""Section 5 web research & synthesis tools: table-to-CSV, webpage watcher, daily briefing."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import ipaddress
import json
import logging
import socket
import urllib.parse
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol, runtime_checkable

import httpx
from lxml import html as lxml_html
from pydantic import Field

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import resolve_approved_path

_USER_AGENT = "AURA-Assistant/1.0 (+local-research)"


def _validate_public_http_url(raw_url: str, *, allow_loopback: bool = False) -> str:
    cleaned = raw_url.strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ToolExecutionError("URL must use http:// or https:// with a valid hostname.")
    host = parsed.hostname.lower()
    if host in {"localhost", "127.0.0.1", "::1"}:
        if not allow_loopback:
            raise ToolExecutionError("Loopback URLs are blocked unless allow_loopback=True.")
        return cleaned
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved:
            if not allow_loopback:
                raise ToolExecutionError(f"Private/reserved IP '{host}' is blocked.")
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None)
            for info in infos:
                addr = info[4][0]
                ip_obj = ipaddress.ip_address(addr)
                if (
                    ip_obj.is_private
                    or ip_obj.is_loopback
                    or ip_obj.is_link_local
                    or ip_obj.is_reserved
                ) and not allow_loopback:
                    raise ToolExecutionError(f"Host '{host}' resolves to a private/loopback IP.")
        except socket.gaierror:
            logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)
    return cleaned


@dataclass(frozen=True)
class FetchedPage:
    url: str
    status_code: int
    text: str


@runtime_checkable
class WebFetchBackend(Protocol):
    """Injectable async HTTP fetch backend for web research tools."""

    async def fetch_text(self, url: str, *, timeout_seconds: float = 15.0) -> FetchedPage: ...


class HttpxWebFetchBackend:
    """Default async httpx fetch backend with explicit User-Agent and redirect handling."""

    async def fetch_text(self, url: str, *, timeout_seconds: float = 15.0) -> FetchedPage:
        async with httpx.AsyncClient(
            timeout=timeout_seconds,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
        ) as client:
            try:
                resp = await client.get(url)
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                raise ToolExecutionError(f"HTTP fetch failed for '{url}': {exc}") from exc
            return FetchedPage(
                url=str(resp.url),
                status_code=int(resp.status_code),
                text=resp.text,
            )


def _extract_tables_from_html(markup: str) -> list[list[list[str]]]:
    doc = lxml_html.fromstring(markup)
    tables_out: list[list[list[str]]] = []
    for tbl in doc.xpath("//table"):
        rows: list[list[str]] = []
        for tr in tbl.xpath(".//tr"):
            cells = [" ".join(cell.text_content().split()) for cell in tr.xpath("./th|./td")]
            if any(cells):
                rows.append(cells)
        if rows:
            tables_out.append(rows)
    return tables_out


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class ExtractWebTablesToCsvInput(StrictToolModel):
    """Extract HTML tables from a URL or raw HTML snippet into a CSV file (Item 47)."""

    output_csv_path: str = Field(min_length=1, max_length=600)
    url: str | None = Field(default=None, min_length=8, max_length=600)
    raw_html: str | None = Field(default=None, min_length=1, max_length=500000)
    table_index: int = Field(default=0, ge=0, le=50)
    allow_loopback: bool = False


class ExtractWebTablesToCsvOutput(StrictToolModel):
    output_csv_path: str
    tables_found: int = Field(ge=0)
    selected_table_index: int = Field(ge=0)
    rows_written: int = Field(ge=0)
    columns_count: int = Field(ge=0)
    preview_rows: tuple[tuple[str, ...], ...] = ()


class WatchWebpageChangesInput(StrictToolModel):
    """Check a webpage for content updates against a persisted local snapshot (Item 48)."""

    url: str = Field(min_length=8, max_length=600)
    watch_name: str = Field(min_length=1, max_length=80)
    xpath_selector: str | None = Field(default=None, min_length=1, max_length=200)
    allow_loopback: bool = False


class WatchWebpageChangesOutput(StrictToolModel):
    watch_name: str
    url: str
    changed: bool
    first_seen: bool
    previous_hash: str | None = None
    current_hash: str
    checked_at_utc: str
    excerpt: str = ""


class PrefetchDailyBriefingInput(StrictToolModel):
    """Fetch and cache a morning briefing (weather, news, tech feeds) locally (Item 46)."""

    sources: tuple[str, ...] = Field(
        default=(
            "https://wttr.in/?format=3",
            "https://hnrss.org/frontpage?count=5",
        ),
        min_length=1,
        max_length=10,
    )
    allow_loopback: bool = False


class BriefingSourceSummary(StrictToolModel):
    url: str
    ok: bool
    status_code: int = 0
    snippet: str = ""


class PrefetchDailyBriefingOutput(StrictToolModel):
    cache_markdown_path: str
    cache_json_path: str
    fetched_at_utc: str
    succeeded_count: int = Field(ge=0)
    total_sources: int = Field(ge=0)
    items: tuple[BriefingSourceSummary, ...] = ()


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class ExtractWebTablesToCsvTool(BaseTool[ExtractWebTablesToCsvInput, ExtractWebTablesToCsvOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        backend: WebFetchBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._backend = backend
        self._metadata = ToolMetadata(
            name="extract_web_tables_to_csv",
            description=(
                "Extract structured HTML tables from a webpage URL or HTML markup and export "
                "the selected table cleanly to a CSV file."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ExtractWebTablesToCsvInput]:
        return ExtractWebTablesToCsvInput

    @property
    def output_model(self) -> type[ExtractWebTablesToCsvOutput]:
        return ExtractWebTablesToCsvOutput

    async def execute(
        self,
        params: ExtractWebTablesToCsvInput,
    ) -> ExtractWebTablesToCsvOutput:
        if not params.url and not params.raw_html:
            raise ToolExecutionError("Provide either 'url' or 'raw_html'.")

        out_path = resolve_approved_path(
            params.output_csv_path,
            self._approved_dirs,
            must_exist=False,
        )
        if out_path.suffix.lower() != ".csv":
            raise ToolExecutionError("output_csv_path must end with '.csv'.")

        if params.raw_html is not None:
            markup = params.raw_html
        else:
            if not (params.url is not None):
                raise ToolExecutionError("Invariant failed: params.url is not None")
            safe_url = _validate_public_http_url(params.url, allow_loopback=params.allow_loopback)
            page = await self._backend.fetch_text(safe_url)
            markup = page.text

        tables = await asyncio.to_thread(_extract_tables_from_html, markup)
        if not tables:
            raise ToolExecutionError("No HTML <table> elements with rows were found.")
        if params.table_index >= len(tables):
            raise ToolExecutionError(
                f"table_index={params.table_index} out of range (found {len(tables)} table(s))."
            )

        selected = tables[params.table_index]
        max_cols = max(len(r) for r in selected)
        padded = [r + [""] * (max_cols - len(r)) for r in selected]

        def _write_csv() -> None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with out_path.open("w", newline="", encoding="utf-8") as fh:
                writer = csv.writer(fh)
                writer.writerows(padded)

        await asyncio.to_thread(_write_csv)
        preview = tuple(tuple(r) for r in padded[:5])
        return ExtractWebTablesToCsvOutput(
            output_csv_path=str(out_path),
            tables_found=len(tables),
            selected_table_index=params.table_index,
            rows_written=len(padded),
            columns_count=max_cols,
            preview_rows=preview,
        )


class WatchWebpageChangesTool(BaseTool[WatchWebpageChangesInput, WatchWebpageChangesOutput]):
    def __init__(self, state_dir: Path, backend: WebFetchBackend) -> None:
        self._state_dir = state_dir
        self._backend = backend
        self._metadata = ToolMetadata(
            name="watch_webpage_changes",
            description=(
                "Watch a webpage or release feed for content changes against a persisted local "
                "hash snapshot and report whether an update occurred."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=True,
            timeout_seconds=25.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[WatchWebpageChangesInput]:
        return WatchWebpageChangesInput

    @property
    def output_model(self) -> type[WatchWebpageChangesOutput]:
        return WatchWebpageChangesOutput

    @staticmethod
    def _extract_normalized_text(markup: str, xpath_selector: str | None) -> str:
        try:
            doc = lxml_html.fromstring(markup)
        except Exception:
            return " ".join(markup.split())
        if xpath_selector:
            nodes = doc.xpath(xpath_selector)
            parts: list[str] = []
            for n in nodes:
                if hasattr(n, "text_content"):
                    parts.append(" ".join(n.text_content().split()))
                else:
                    parts.append(" ".join(str(n).split()))
            return "\n".join(p for p in parts if p)
        return " ".join(doc.text_content().split())

    async def execute(self, params: WatchWebpageChangesInput) -> WatchWebpageChangesOutput:
        safe_url = _validate_public_http_url(params.url, allow_loopback=params.allow_loopback)
        page = await self._backend.fetch_text(safe_url)
        normalized = await asyncio.to_thread(
            self._extract_normalized_text,
            page.text,
            params.xpath_selector,
        )
        cur_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        safe_slug = (
            "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in params.watch_name).strip(
                "_"
            )
            or "watch"
        )
        state_file = self._state_dir / f"{safe_slug}.json"
        now_iso = datetime.now(UTC).isoformat()

        def _update_state() -> tuple[bool, bool, str | None]:
            self._state_dir.mkdir(parents=True, exist_ok=True)
            prev_hash: str | None = None
            if state_file.exists():
                try:
                    old_data = json.loads(state_file.read_text(encoding="utf-8"))
                    prev_hash = str(old_data.get("sha256") or "") or None
                except Exception:
                    prev_hash = None
            first_seen = prev_hash is None
            changed = (not first_seen) and (prev_hash != cur_hash)
            state_file.write_text(
                json.dumps(
                    {
                        "watch_name": params.watch_name,
                        "url": safe_url,
                        "sha256": cur_hash,
                        "checked_at_utc": now_iso,
                        "excerpt": normalized[:500],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            return first_seen, changed, prev_hash

        first_seen, changed, prev_hash = await asyncio.to_thread(_update_state)
        return WatchWebpageChangesOutput(
            watch_name=params.watch_name,
            url=safe_url,
            changed=changed,
            first_seen=first_seen,
            previous_hash=prev_hash,
            current_hash=cur_hash,
            checked_at_utc=now_iso,
            excerpt=normalized[:400],
        )


class PrefetchDailyBriefingTool(BaseTool[PrefetchDailyBriefingInput, PrefetchDailyBriefingOutput]):
    def __init__(self, cache_dir: Path, backend: WebFetchBackend) -> None:
        self._cache_dir = cache_dir
        self._backend = backend
        self._metadata = ToolMetadata(
            name="prefetch_daily_briefing",
            description=(
                "Pre-fetch and locally cache morning weather, news, and tech update feeds into "
                "Markdown and JSON snapshots."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=True,
            timeout_seconds=45.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[PrefetchDailyBriefingInput]:
        return PrefetchDailyBriefingInput

    @property
    def output_model(self) -> type[PrefetchDailyBriefingOutput]:
        return PrefetchDailyBriefingOutput

    async def execute(
        self,
        params: PrefetchDailyBriefingInput,
    ) -> PrefetchDailyBriefingOutput:
        summaries: list[BriefingSourceSummary] = []
        for raw_src in params.sources:
            try:
                safe_url = _validate_public_http_url(raw_src, allow_loopback=params.allow_loopback)
                page = await self._backend.fetch_text(safe_url, timeout_seconds=12.0)
                cleaned = " ".join(page.text.split())[:600]
                summaries.append(
                    BriefingSourceSummary(
                        url=safe_url,
                        ok=True,
                        status_code=page.status_code,
                        snippet=cleaned,
                    )
                )
            except Exception as exc:
                summaries.append(
                    BriefingSourceSummary(
                        url=raw_src,
                        ok=False,
                        status_code=0,
                        snippet=str(exc)[:300],
                    )
                )

        now_iso = datetime.now(UTC).isoformat()
        md_path = self._cache_dir / "latest_briefing.md"
        json_path = self._cache_dir / "latest_briefing.json"

        def _persist() -> None:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            md_lines = [f"# Daily Briefing ({now_iso})", ""]
            for item in summaries:
                state = "OK" if item.ok else "FAILED"
                md_lines.append(f"## [{state}] {item.url}")
                md_lines.append(item.snippet or "(empty)")
                md_lines.append("")
            md_path.write_text("\n".join(md_lines), encoding="utf-8")
            json_path.write_text(
                json.dumps(
                    {
                        "fetched_at_utc": now_iso,
                        "items": [s.model_dump() for s in summaries],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        await asyncio.to_thread(_persist)
        ok_count = sum(1 for s in summaries if s.ok)
        return PrefetchDailyBriefingOutput(
            cache_markdown_path=str(md_path),
            cache_json_path=str(json_path),
            fetched_at_utc=now_iso,
            succeeded_count=ok_count,
            total_sources=len(summaries),
            items=tuple(summaries),
        )


def create_web_research_tools(
    *,
    approved_directories: Iterable[Path],
    data_dir: Path,
    backend: WebFetchBackend | None = None,
) -> tuple[Tool, ...]:
    """Create Section 5 web research & synthesis tools (Items 46-48)."""
    active_backend = backend or HttpxWebFetchBackend()
    return (
        ExtractWebTablesToCsvTool(approved_directories, active_backend),
        WatchWebpageChangesTool(data_dir / "web_watches", active_backend),
        PrefetchDailyBriefingTool(data_dir / "briefings", active_backend),
    )
