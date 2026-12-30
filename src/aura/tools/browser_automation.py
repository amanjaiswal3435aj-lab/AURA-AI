"""Controlled Phase 8 browser and internet automation tools built on Playwright."""

from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator

from aura.browser.contracts import (
    UNTRUSTED_WEB_NOTICE,
    BrowserError,
    BrowserTabInfo,
    CitationRecord,
    DownloadReceipt,
    SearchResultItem,
    VerificationReport,
)
from aura.browser.research import (
    build_citation,
    summarize_page_text,
    verify_research_result,
)
from aura.browser.session_manager import BrowserSessionManager
from aura.browser.untrusted import fence_untrusted_web_content
from aura.tools.base import BaseTool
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
    normalize_approved_roots,
    resolve_approved_path,
)

# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class BrowserListTabsInput(StrictToolModel):
    """Input schema for listing open isolated browser tabs."""


class BrowserListTabsOutput(StrictToolModel):
    """Output schema for open browser tabs."""

    browser_running: bool
    tabs: list[BrowserTabInfo]


class BrowserOpenTabInput(StrictToolModel):
    """Input schema for opening a new isolated browser tab."""

    url: str | None = Field(default=None, min_length=1, max_length=2048)


class BrowserOpenTabOutput(StrictToolModel):
    """Output schema for opening a new browser tab."""

    tab: BrowserTabInfo


class BrowserSwitchTabInput(StrictToolModel):
    """Input schema for switching the active isolated browser tab."""

    tab_id: str = Field(min_length=1, max_length=64)


class BrowserSwitchTabOutput(StrictToolModel):
    """Output schema for switching the active browser tab."""

    tab: BrowserTabInfo


class BrowserCloseTabInput(StrictToolModel):
    """Input schema for closing an isolated browser tab."""

    tab_id: str = Field(min_length=1, max_length=64)


class BrowserCloseTabOutput(StrictToolModel):
    """Output schema for closing a browser tab."""

    tab_id: str
    closed: bool


class BrowserNavigateInput(StrictToolModel):
    """Input schema for navigating a browser tab to an authorized URL."""

    url: str = Field(min_length=1, max_length=2048)
    tab_id: str | None = Field(default=None, min_length=1, max_length=64)
    wait_until: Literal["domcontentloaded", "load", "networkidle"] = "domcontentloaded"


class BrowserNavigateOutput(StrictToolModel):
    """Output schema for browser navigation with untrusted content notice."""

    tab_id: str
    requested_url: str
    final_url: str
    title: str
    status_code: int | None = None
    text_digest: str
    preview: str
    untrusted_notice: str = UNTRUSTED_WEB_NOTICE
    injection_warnings: list[str] = Field(default_factory=list)


class BrowserSearchInput(StrictToolModel):
    """Input schema for bounded web search inside the isolated browser."""

    query: str = Field(min_length=1, max_length=300)
    max_results: int = Field(default=5, ge=1, le=10)
    tab_id: str | None = Field(default=None, min_length=1, max_length=64)


class BrowserSearchOutput(StrictToolModel):
    """Output schema for filtered, untrusted search results."""

    query: str
    results: list[SearchResultItem]
    untrusted_notice: str = UNTRUSTED_WEB_NOTICE


class BrowserExtractTextInput(StrictToolModel):
    """Input schema for extracting visible text from an open browser tab."""

    tab_id: str | None = Field(default=None, min_length=1, max_length=64)
    selector: str | None = Field(default=None, min_length=1, max_length=256)
    max_chars: int = Field(default=8000, ge=256, le=32000)


class BrowserExtractTextOutput(StrictToolModel):
    """Output schema carrying untrusted-fenced page text and digest."""

    tab_id: str
    url: str
    title: str
    text_digest: str
    fenced_text: str
    untrusted_notice: str = UNTRUSTED_WEB_NOTICE
    injection_warnings: list[str] = Field(default_factory=list)


class BrowserSummarizePageInput(StrictToolModel):
    """Input schema for summarizing an already-opened browser page."""

    tab_id: str | None = Field(default=None, min_length=1, max_length=64)
    focus_query: str = Field(default="", max_length=300)
    max_bullets: int = Field(default=5, ge=1, le=10)


class BrowserSummarizePageOutput(StrictToolModel):
    """Output schema for grounded extractive page summarization with citation."""

    tab_id: str
    url: str
    title: str
    summary: str
    fenced_summary: str
    citation: CitationRecord
    untrusted_notice: str = UNTRUSTED_WEB_NOTICE
    injection_warnings: list[str] = Field(default_factory=list)


class BrowserFillFormInput(StrictToolModel):
    """Input schema for filling non-sensitive form inputs in an isolated tab."""

    fields: dict[str, str] = Field(min_length=1, max_length=20)
    tab_id: str | None = Field(default=None, min_length=1, max_length=64)
    submit_selector: str | None = Field(default=None, min_length=1, max_length=256)

    @field_validator("fields")
    @classmethod
    def validate_field_bounds(cls, values: dict[str, str]) -> dict[str, str]:
        """Reject blank selectors and excessively long form values."""
        cleaned: dict[str, str] = {}
        for selector, raw_val in values.items():
            key = selector.strip()
            if not key or len(key) > 256:
                raise ValueError("Form field selector must be 1..256 non-blank characters.")
            if len(raw_val) > 4000:
                raise ValueError(f"Form value for '{key}' exceeds 4000 characters.")
            cleaned[key] = raw_val
        return cleaned


class BrowserFillFormOutput(StrictToolModel):
    """Output schema after controlled form fill/submission."""

    tab_id: str
    final_url: str
    title: str
    filled_selectors: list[str]
    submitted: bool
    untrusted_notice: str = UNTRUSTED_WEB_NOTICE
    injection_warnings: list[str] = Field(default_factory=list)


class BrowserDownloadFileInput(StrictToolModel):
    """Input schema for downloading an authorized URL into an approved local directory."""

    url: str = Field(min_length=1, max_length=2048)
    destination_path: str = Field(min_length=1, max_length=1024)
    overwrite: bool = False
    tab_id: str | None = Field(default=None, min_length=1, max_length=64)


class BrowserDownloadFileOutput(StrictToolModel):
    """Output schema for verified file downloads."""

    receipt: DownloadReceipt


class BrowserUploadFileInput(StrictToolModel):
    """Input schema for uploading an approved local file to a web file input."""

    selector: str = Field(min_length=1, max_length=256)
    file_path: str = Field(min_length=1, max_length=1024)
    tab_id: str | None = Field(default=None, min_length=1, max_length=64)


class BrowserUploadFileOutput(StrictToolModel):
    """Output schema after controlled browser file upload."""

    tab_id: str
    final_url: str
    selector: str
    uploaded_file: str
    size_bytes: int = Field(ge=0)


class BrowserResearchInput(StrictToolModel):
    """Input schema for multi-step web research with citations and verification."""

    query: str = Field(min_length=2, max_length=300)
    urls: list[str] = Field(default_factory=list, max_length=5)
    max_sources: int = Field(default=3, ge=1, le=5)
    max_bullets_per_source: int = Field(default=3, ge=1, le=6)


class BrowserResearchOutput(StrictToolModel):
    """Output schema containing fenced research findings, citations, and verification."""

    query: str
    visited_urls: list[str]
    summary: str
    fenced_findings: str
    citations: list[CitationRecord]
    verification: VerificationReport
    untrusted_notice: str = UNTRUSTED_WEB_NOTICE
    injection_warnings: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class BrowserListTabsTool(BaseTool[BrowserListTabsInput, BrowserListTabsOutput]):
    """List open tabs inside the isolated browser context."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_list_tabs",
            description="List open tabs inside AURA's isolated browser context.",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=10.0,
        )

    @property
    def input_model(self) -> type[BrowserListTabsInput]:
        return BrowserListTabsInput

    @property
    def output_model(self) -> type[BrowserListTabsOutput]:
        return BrowserListTabsOutput

    async def execute(self, params: BrowserListTabsInput) -> BrowserListTabsOutput:
        _ = params
        try:
            tabs = await self._manager.list_tabs()
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return BrowserListTabsOutput(
            browser_running=self._manager.is_browser_running,
            tabs=list(tabs),
        )


class BrowserOpenTabTool(BaseTool[BrowserOpenTabInput, BrowserOpenTabOutput]):
    """Open a new isolated browser tab and optionally load an authorized URL."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_open_tab",
            description="Open a new tab in the isolated browser context with optional URL.",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def input_model(self) -> type[BrowserOpenTabInput]:
        return BrowserOpenTabInput

    @property
    def output_model(self) -> type[BrowserOpenTabOutput]:
        return BrowserOpenTabOutput

    async def execute(self, params: BrowserOpenTabInput) -> BrowserOpenTabOutput:
        try:
            tab = await self._manager.open_tab(params.url)
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return BrowserOpenTabOutput(tab=tab)


class BrowserSwitchTabTool(BaseTool[BrowserSwitchTabInput, BrowserSwitchTabOutput]):
    """Switch active focus to another open tab inside the isolated browser context."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_switch_tab",
            description="Switch active focus to an existing tab in the isolated browser context.",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def input_model(self) -> type[BrowserSwitchTabInput]:
        return BrowserSwitchTabInput

    @property
    def output_model(self) -> type[BrowserSwitchTabOutput]:
        return BrowserSwitchTabOutput

    async def execute(self, params: BrowserSwitchTabInput) -> BrowserSwitchTabOutput:
        try:
            tab = await self._manager.switch_tab(params.tab_id)
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return BrowserSwitchTabOutput(tab=tab)


class BrowserCloseTabTool(BaseTool[BrowserCloseTabInput, BrowserCloseTabOutput]):
    """Close an open tab inside the isolated browser context."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_close_tab",
            description="Close one open tab inside the isolated browser context.",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=10.0,
        )

    @property
    def input_model(self) -> type[BrowserCloseTabInput]:
        return BrowserCloseTabInput

    @property
    def output_model(self) -> type[BrowserCloseTabOutput]:
        return BrowserCloseTabOutput

    async def execute(self, params: BrowserCloseTabInput) -> BrowserCloseTabOutput:
        try:
            closed = await self._manager.close_tab(params.tab_id)
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return BrowserCloseTabOutput(tab_id=params.tab_id, closed=closed)


class BrowserNavigateTool(BaseTool[BrowserNavigateInput, BrowserNavigateOutput]):
    """Navigate an isolated browser tab to an authorized HTTPS URL."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_navigate",
            description="Navigate an isolated browser tab to an authorized webpage URL.",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def input_model(self) -> type[BrowserNavigateInput]:
        return BrowserNavigateInput

    @property
    def output_model(self) -> type[BrowserNavigateOutput]:
        return BrowserNavigateOutput

    async def execute(self, params: BrowserNavigateInput) -> BrowserNavigateOutput:
        try:
            snap = await self._manager.navigate(
                params.url,
                tab_id=params.tab_id,
                wait_until=params.wait_until,
            )
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        preview = snap.text[:600] + ("..." if len(snap.text) > 600 else "")
        return BrowserNavigateOutput(
            tab_id=snap.tab_id,
            requested_url=snap.url,
            final_url=snap.final_url,
            title=snap.title,
            status_code=snap.status_code,
            text_digest=snap.text_digest,
            preview=preview,
            injection_warnings=list(snap.injection_warnings),
        )


class BrowserSearchTool(BaseTool[BrowserSearchInput, BrowserSearchOutput]):
    """Search the web via the configured search provider inside the isolated browser."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_search",
            description="Search for webpages using the isolated browser and filter allowed links.",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=30.0,
        )

    @property
    def input_model(self) -> type[BrowserSearchInput]:
        return BrowserSearchInput

    @property
    def output_model(self) -> type[BrowserSearchOutput]:
        return BrowserSearchOutput

    async def execute(self, params: BrowserSearchInput) -> BrowserSearchOutput:
        try:
            results = await self._manager.search(
                params.query,
                max_results=params.max_results,
                tab_id=params.tab_id,
            )
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return BrowserSearchOutput(query=params.query, results=list(results))


class BrowserExtractTextTool(BaseTool[BrowserExtractTextInput, BrowserExtractTextOutput]):
    """Extract sanitized visible text from an already-opened browser tab."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_extract_text",
            description="Extract sanitized visible text from an open isolated browser tab.",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=15.0,
            max_output_chars=40000,
        )

    @property
    def input_model(self) -> type[BrowserExtractTextInput]:
        return BrowserExtractTextInput

    @property
    def output_model(self) -> type[BrowserExtractTextOutput]:
        return BrowserExtractTextOutput

    async def execute(self, params: BrowserExtractTextInput) -> BrowserExtractTextOutput:
        try:
            snap = await self._manager.extract_page(
                tab_id=params.tab_id,
                selector=params.selector,
                max_chars=params.max_chars,
            )
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return BrowserExtractTextOutput(
            tab_id=snap.tab_id,
            url=snap.final_url,
            title=snap.title,
            text_digest=snap.text_digest,
            fenced_text=snap.fenced_text,
            injection_warnings=list(snap.injection_warnings),
        )


class BrowserSummarizePageTool(BaseTool[BrowserSummarizePageInput, BrowserSummarizePageOutput]):
    """Summarize the currently loaded page in an open tab with verifiable citation."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_summarize_page",
            description="Summarize an open browser page and return a grounded citation record.",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=15.0,
        )

    @property
    def input_model(self) -> type[BrowserSummarizePageInput]:
        return BrowserSummarizePageInput

    @property
    def output_model(self) -> type[BrowserSummarizePageOutput]:
        return BrowserSummarizePageOutput

    async def execute(self, params: BrowserSummarizePageInput) -> BrowserSummarizePageOutput:
        try:
            snap = await self._manager.extract_page(tab_id=params.tab_id)
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        summary = summarize_page_text(
            snap.text,
            title=snap.title,
            query=params.focus_query,
            max_bullets=params.max_bullets,
        )
        citation = build_citation(snap, index=1)
        fenced = fence_untrusted_web_content(
            summary,
            source_url=snap.final_url,
            label="PAGE_SUMMARY",
        )
        return BrowserSummarizePageOutput(
            tab_id=snap.tab_id,
            url=snap.final_url,
            title=snap.title,
            summary=summary,
            fenced_summary=fenced,
            citation=citation,
            injection_warnings=list(snap.injection_warnings),
        )


class BrowserFillFormTool(BaseTool[BrowserFillFormInput, BrowserFillFormOutput]):
    """Fill non-sensitive web form inputs and optionally click submit after approval."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_fill_form",
            description="Fill non-sensitive form inputs in an isolated tab (approval-gated).",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def input_model(self) -> type[BrowserFillFormInput]:
        return BrowserFillFormInput

    @property
    def output_model(self) -> type[BrowserFillFormOutput]:
        return BrowserFillFormOutput

    async def execute(self, params: BrowserFillFormInput) -> BrowserFillFormOutput:
        try:
            snap = await self._manager.fill_form(
                params.fields,
                tab_id=params.tab_id,
                submit_selector=params.submit_selector,
            )
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return BrowserFillFormOutput(
            tab_id=snap.tab_id,
            final_url=snap.final_url,
            title=snap.title,
            filled_selectors=list(params.fields.keys()),
            submitted=params.submit_selector is not None,
            injection_warnings=list(snap.injection_warnings),
        )


class BrowserDownloadFileTool(BaseTool[BrowserDownloadFileInput, BrowserDownloadFileOutput]):
    """Download an authorized file into an approved local directory with SHA-256 receipt."""

    def __init__(
        self,
        manager: BrowserSessionManager,
        approved_directories: Sequence[Path],
    ) -> None:
        self._manager = manager
        self._roots = normalize_approved_roots(approved_directories)

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_download_file",
            description="Download an authorized URL into an approved directory (approval-gated).",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=60.0,
        )

    @property
    def input_model(self) -> type[BrowserDownloadFileInput]:
        return BrowserDownloadFileInput

    @property
    def output_model(self) -> type[BrowserDownloadFileOutput]:
        return BrowserDownloadFileOutput

    async def execute(self, params: BrowserDownloadFileInput) -> BrowserDownloadFileOutput:
        try:
            dest = resolve_approved_path(
                params.destination_path,
                self._roots,
                must_exist=False,
            )
        except PathSecurityError as exc:
            raise ToolExecutionError(str(exc)) from exc

        if dest.exists() and not params.overwrite:
            raise ToolExecutionError(f"Destination '{dest}' already exists and overwrite=False.")
        if dest.exists() and dest.is_dir():
            raise ToolExecutionError(f"Destination '{dest}' is an existing directory.")

        try:
            receipt = await self._manager.download_file(
                params.url,
                dest,
                tab_id=params.tab_id,
            )
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return BrowserDownloadFileOutput(receipt=receipt)


class BrowserUploadFileTool(BaseTool[BrowserUploadFileInput, BrowserUploadFileOutput]):
    """Upload a verified file from an approved local directory to a web file input."""

    def __init__(
        self,
        manager: BrowserSessionManager,
        approved_directories: Sequence[Path],
    ) -> None:
        self._manager = manager
        self._roots = normalize_approved_roots(approved_directories)

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_upload_file",
            description="Upload an approved local file to a webpage file input (approval-gated).",
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def input_model(self) -> type[BrowserUploadFileInput]:
        return BrowserUploadFileInput

    @property
    def output_model(self) -> type[BrowserUploadFileOutput]:
        return BrowserUploadFileOutput

    async def execute(self, params: BrowserUploadFileInput) -> BrowserUploadFileOutput:
        try:
            source = resolve_approved_path(
                params.file_path,
                self._roots,
                must_exist=True,
            )
        except PathSecurityError as exc:
            raise ToolExecutionError(str(exc)) from exc

        if not source.is_file():
            raise ToolExecutionError(f"Upload path '{source}' is not a regular file.")
        try:
            assert_not_secret_file(source)
        except PathSecurityError as exc:
            raise ToolExecutionError(str(exc)) from exc
        size_bytes = source.stat().st_size

        try:
            snap = await self._manager.upload_file(
                params.selector,
                source,
                tab_id=params.tab_id,
            )
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return BrowserUploadFileOutput(
            tab_id=snap.tab_id,
            final_url=snap.final_url,
            selector=params.selector,
            uploaded_file=str(source),
            size_bytes=size_bytes,
        )


class BrowserResearchTool(BaseTool[BrowserResearchInput, BrowserResearchOutput]):
    """Run a multi-source isolated research workflow with citations and result verification."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_research",
            description=(
                "Research authorized webpages, summarize findings, collect citations, "
                "and verify source integrity."
            ),
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=False,
            idempotent=True,
            retryable=False,
            timeout_seconds=60.0,
            max_output_chars=48000,
        )

    @property
    def input_model(self) -> type[BrowserResearchInput]:
        return BrowserResearchInput

    @property
    def output_model(self) -> type[BrowserResearchOutput]:
        return BrowserResearchOutput

    async def execute(self, params: BrowserResearchInput) -> BrowserResearchOutput:
        try:
            target_urls: list[str] = list(params.urls[: params.max_sources])
            if not target_urls:
                search_items = await self._manager.search(
                    params.query,
                    max_results=params.max_sources,
                )
                target_urls = [item.url for item in search_items[: params.max_sources]]

            visited_urls: list[str] = []
            citations: list[CitationRecord] = []
            sections: list[str] = []
            warnings: list[str] = []

            for idx, url in enumerate(target_urls, start=1):
                snap = await self._manager.navigate(url)
                visited_urls.append(snap.final_url)
                citation = build_citation(snap, index=idx)
                citations.append(citation)
                for w in snap.injection_warnings:
                    if w not in warnings:
                        warnings.append(w)
                source_summary = summarize_page_text(
                    snap.text,
                    title=snap.title,
                    query=params.query,
                    max_bullets=params.max_bullets_per_source,
                    max_chars=1200,
                )
                sections.append(
                    f"Source {citation.citation_id} {citation.title} ({citation.url}):\n"
                    f"{source_summary}"
                )
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc

        combined_summary = (
            "\n\n".join(sections)
            if sections
            else (f"No authorized web sources were retrieved for query '{params.query}'.")
        )
        cfg = self._manager.config
        verification = verify_research_result(
            combined_summary,
            citations,
            visited_urls,
            allowed_domains=tuple(cfg.allowed_domains),
            blocked_domains=tuple(cfg.blocked_domains),
            allow_http=cfg.allow_http,
        )
        fenced = fence_untrusted_web_content(
            combined_summary,
            source_url=", ".join(visited_urls) if visited_urls else "none",
            label="RESEARCH_FINDINGS",
        )
        return BrowserResearchOutput(
            query=params.query,
            visited_urls=visited_urls,
            summary=combined_summary,
            fenced_findings=fenced,
            citations=citations,
            verification=verification,
            injection_warnings=warnings,
        )


BrowserInteractAction = Literal[
    "click",
    "double_click",
    "type",
    "press_key",
    "scroll",
    "wait",
    "back",
    "forward",
    "reload",
]


class BrowserInteractiveElement(StrictToolModel):
    """Compact summary of one visible interactive DOM element."""

    index: int
    tag: str
    role: str
    label: str
    selector: str
    value_preview: str = ""
    href: str = ""
    disabled: bool = False


class BrowserInspectPageInput(StrictToolModel):
    """Input for inspecting visible interactive controls on an open browser tab."""

    tab_id: str | None = Field(default=None, min_length=1, max_length=64)
    max_elements: int = Field(default=35, ge=1, le=80)


class BrowserInspectPageOutput(StrictToolModel):
    """Numbered interactive elements observed on the active browser page."""

    tab_id: str
    url: str
    title: str
    elements: list[BrowserInteractiveElement]
    total_found: int
    truncated: bool = False
    injection_warnings: list[str] = Field(default_factory=list)


class BrowserInteractInput(StrictToolModel):
    """Input for universal interactive browser control (click, type, key, scroll, wait)."""

    action: BrowserInteractAction
    tab_id: str | None = Field(default=None, min_length=1, max_length=64)
    element_index: int | None = Field(default=None, ge=1, le=200)
    selector: str | None = Field(default=None, min_length=1, max_length=240)
    text: str | None = Field(default=None, max_length=2000)
    key: str | None = Field(default=None, min_length=1, max_length=64)
    scroll_y: int = Field(default=600, ge=-5000, le=5000)
    wait_ms: int = Field(default=300, ge=0, le=10000)
    submit: bool = False


class BrowserInteractOutput(StrictToolModel):
    """Sanitized page state observed immediately after a browser interaction."""

    tab_id: str
    action: BrowserInteractAction
    url: str
    title: str
    text_digest: str
    fenced_text: str
    injection_warnings: list[str] = Field(default_factory=list)


class BrowserInspectPageTool(BaseTool[BrowserInspectPageInput, BrowserInspectPageOutput]):
    """Inspect visible interactive DOM elements (buttons, inputs, links, players) in a tab."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_inspect_page",
            description=(
                "List numbered visible interactive elements (buttons, inputs, links, tabs, "
                "media controls) on the active browser page so subsequent actions can target them."
            ),
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.READ_ONLY,
            side_effects=False,
            idempotent=True,
            retryable=True,
            timeout_seconds=15.0,
            max_output_chars=16000,
        )

    @property
    def input_model(self) -> type[BrowserInspectPageInput]:
        return BrowserInspectPageInput

    @property
    def output_model(self) -> type[BrowserInspectPageOutput]:
        return BrowserInspectPageOutput

    async def execute(self, params: BrowserInspectPageInput) -> BrowserInspectPageOutput:
        try:
            data = await self._manager.inspect_page_elements(
                tab_id=params.tab_id,
                max_elements=params.max_elements,
            )
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        elements = [
            BrowserInteractiveElement.model_validate(item) for item in data.get("elements", [])
        ]
        return BrowserInspectPageOutput(
            tab_id=str(data.get("tab_id") or ""),
            url=str(data.get("url") or ""),
            title=str(data.get("title") or ""),
            elements=elements,
            total_found=int(data.get("total_found", len(elements))),
            truncated=bool(data.get("truncated", False)),
            injection_warnings=list(data.get("injection_warnings", [])),
        )


class BrowserInteractTool(BaseTool[BrowserInteractInput, BrowserInteractOutput]):
    """Click, type, press keys, scroll, wait, or navigate history on any open browser page."""

    def __init__(self, manager: BrowserSessionManager) -> None:
        self._manager = manager

    @property
    def metadata(self) -> ToolMetadata:
        return ToolMetadata(
            name="browser_interact",
            description=(
                "Interact with any web page element by index, CSS selector, or visible text: "
                "click, double_click, type (with optional submit), press_key, scroll, wait, "
                "back, forward, or reload."
            ),
            category=ToolCategory.WEB,
            risk_level=ToolRiskLevel.EXTERNAL_NETWORK,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=25.0,
            max_output_chars=16000,
        )

    @property
    def input_model(self) -> type[BrowserInteractInput]:
        return BrowserInteractInput

    @property
    def output_model(self) -> type[BrowserInteractOutput]:
        return BrowserInteractOutput

    async def execute(self, params: BrowserInteractInput) -> BrowserInteractOutput:
        try:
            snap = await self._manager.interact_page(
                action=params.action,
                tab_id=params.tab_id,
                selector=params.selector,
                element_index=params.element_index,
                text=params.text,
                key=params.key,
                scroll_y=params.scroll_y,
                wait_ms=params.wait_ms,
                submit=params.submit,
            )
        except BrowserError as exc:
            raise ToolExecutionError(str(exc)) from exc
        return BrowserInteractOutput(
            tab_id=snap.tab_id,
            action=params.action,
            url=snap.final_url,
            title=snap.title,
            text_digest=snap.text_digest,
            fenced_text=snap.fenced_text,
            injection_warnings=list(snap.injection_warnings),
        )


def create_browser_tools(
    manager: BrowserSessionManager,
    approved_directories: Sequence[Path] = (),
) -> tuple[BaseTool[StrictToolModel, StrictToolModel], ...]:
    """Build all 12 controlled Phase 8 browser and internet automation tools."""
    return (
        BrowserListTabsTool(manager),
        BrowserOpenTabTool(manager),
        BrowserSwitchTabTool(manager),
        BrowserCloseTabTool(manager),
        BrowserNavigateTool(manager),
        BrowserSearchTool(manager),
        BrowserExtractTextTool(manager),
        BrowserSummarizePageTool(manager),
        BrowserFillFormTool(manager),
        BrowserDownloadFileTool(manager, approved_directories),
        BrowserUploadFileTool(manager, approved_directories),
        BrowserResearchTool(manager),
        BrowserInspectPageTool(manager),
        BrowserInteractTool(manager),
    )
