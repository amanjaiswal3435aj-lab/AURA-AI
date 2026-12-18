"""Lifecycle-managed isolated browser session coordinator."""

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from aura.browser.backend import BrowserBackend, PlaywrightBrowserBackend
from aura.browser.contracts import (
    BrowserConfig,
    BrowserLifecycleError,
    BrowserSecurityError,
    BrowserTabInfo,
    DownloadReceipt,
    PageSnapshot,
    SearchResultItem,
)
from aura.browser.untrusted import (
    compute_content_digest,
    fence_untrusted_web_content,
    sanitize_untrusted_text,
)
from aura.browser.url_security import is_sensitive_form_field, validate_and_normalize_url


class BrowserSessionManager:
    """Manage lazy isolated browser startup, tab operations, and guaranteed shutdown."""

    def __init__(
        self,
        config: BrowserConfig | None = None,
        *,
        backend: BrowserBackend | None = None,
    ) -> None:
        self._config = config or BrowserConfig()
        self._backend: BrowserBackend = backend or PlaywrightBrowserBackend(self._config)
        self._lock = asyncio.Lock()
        self._started = False
        self._stopping = False

    @property
    def name(self) -> str:
        """Lifecycle component identifier."""
        return "browser_session_manager"

    @property
    def config(self) -> BrowserConfig:
        """Return immutable browser configuration."""
        return self._config

    @property
    def is_browser_running(self) -> bool:
        """Return whether the underlying browser process/context is currently live."""
        return self._backend.is_running

    async def start(self) -> None:
        """Mark manager active without spawning Chromium eagerly at app boot."""
        async with self._lock:
            self._stopping = False
            self._started = True

    async def stop(self) -> None:
        """Idempotently shut down any active isolated browser context and tabs."""
        async with self._lock:
            self._stopping = True
            self._started = False
            if self._backend.is_running:
                await self._backend.stop()

    def _ensure_ready(self) -> None:
        if self._stopping:
            raise BrowserLifecycleError("BrowserSessionManager is shutting down.")

    def _enforce_snapshot_sanitization(self, snapshot: PageSnapshot) -> PageSnapshot:
        """Defense-in-depth: guarantee every returned snapshot is sanitized and fenced."""
        safe_title, title_w = sanitize_untrusted_text(snapshot.title, max_chars=300)
        safe_text, text_w = sanitize_untrusted_text(
            snapshot.text,
            max_chars=self._config.max_page_text_chars,
        )
        warnings = tuple(dict.fromkeys((*snapshot.injection_warnings, *title_w, *text_w)))
        return PageSnapshot(
            tab_id=snapshot.tab_id,
            url=snapshot.url,
            final_url=snapshot.final_url,
            title=safe_title,
            status_code=snapshot.status_code,
            content_type=snapshot.content_type,
            text=safe_text,
            fenced_text=fence_untrusted_web_content(safe_text, source_url=snapshot.final_url),
            text_digest=compute_content_digest(safe_text),
            extracted_at=snapshot.extracted_at,
            injection_warnings=warnings,
        )

    async def list_tabs(self) -> tuple[BrowserTabInfo, ...]:
        """List currently open isolated browser tabs without launching Chromium."""
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                return ()
            return await self._backend.list_tabs()

    async def open_tab(self, url: str | None = None) -> BrowserTabInfo:
        """Open a new isolated browser tab, validating optional initial URL."""
        safe_url: str | None = None
        if url is not None:
            safe_url = validate_and_normalize_url(
                url,
                allowed_domains=self._config.allowed_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
                allow_unrestricted_domains=self._config.allow_unrestricted_domains,
            )
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                await self._backend.start()
            existing = await self._backend.list_tabs()
            if len(existing) >= self._config.max_tabs:
                raise BrowserLifecycleError(
                    f"Maximum open tab limit ({self._config.max_tabs}) reached."
                )
            return await self._backend.open_tab(safe_url)

    async def switch_tab(self, tab_id: str) -> BrowserTabInfo:
        """Activate an existing tab inside the isolated browser context."""
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                raise BrowserLifecycleError("No browser session is currently running.")
            return await self._backend.switch_tab(tab_id)

    async def close_tab(self, tab_id: str) -> bool:
        """Close one tab inside the isolated browser context."""
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                return False
            return await self._backend.close_tab(tab_id)

    async def navigate(
        self,
        url: str,
        *,
        tab_id: str | None = None,
        wait_until: str = "domcontentloaded",
    ) -> PageSnapshot:
        """Navigate an isolated tab to a validated URL and return a fenced snapshot."""
        safe_url = validate_and_normalize_url(
            url,
            allowed_domains=self._config.allowed_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
            allow_unrestricted_domains=self._config.allow_unrestricted_domains,
        )
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                await self._backend.start()
            snapshot = await self._backend.navigate(
                safe_url,
                tab_id=tab_id,
                wait_until=wait_until,
            )
            validate_and_normalize_url(
                snapshot.final_url,
                allowed_domains=self._config.allowed_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
                allow_unrestricted_domains=self._config.allow_unrestricted_domains,
            )
            return self._enforce_snapshot_sanitization(snapshot)

    async def extract_page(
        self,
        *,
        tab_id: str | None = None,
        selector: str | None = None,
        max_chars: int | None = None,
    ) -> PageSnapshot:
        """Extract visible text from an already-open isolated tab."""
        bounded = min(
            max_chars or self._config.max_page_text_chars,
            self._config.max_page_text_chars,
        )
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                raise BrowserLifecycleError("No browser session is currently running.")
            snapshot = await self._backend.extract_page(
                tab_id=tab_id,
                selector=selector,
                max_chars=bounded,
            )
            return self._enforce_snapshot_sanitization(snapshot)

    async def search(
        self,
        query: str,
        *,
        max_results: int = 5,
        tab_id: str | None = None,
    ) -> tuple[SearchResultItem, ...]:
        """Run a bounded search query and filter returned links through URL security."""
        cleaned_query = query.strip()
        if not cleaned_query:
            raise BrowserLifecycleError("Search query must not be empty.")
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                await self._backend.start()
            raw_items = await self._backend.search(
                cleaned_query,
                max_results=max_results,
                tab_id=tab_id,
            )
            filtered: list[SearchResultItem] = []
            for item in raw_items:
                try:
                    safe_url = validate_and_normalize_url(
                        item.url,
                        allowed_domains=self._config.allowed_domains,
                        blocked_domains=self._config.blocked_domains,
                        allow_http=self._config.allow_http,
                        allow_unrestricted_domains=self._config.allow_unrestricted_domains,
                    )
                except BrowserSecurityError:
                    continue
                safe_title, _ = sanitize_untrusted_text(item.title, max_chars=240)
                safe_snippet, _ = sanitize_untrusted_text(item.snippet, max_chars=500)
                filtered.append(
                    SearchResultItem(
                        rank=len(filtered) + 1,
                        title=safe_title or safe_url,
                        url=safe_url,
                        domain=item.domain,
                        snippet=safe_snippet,
                    )
                )
                if len(filtered) >= max_results:
                    break
            return tuple(filtered)

    async def fill_form(
        self,
        fields: Mapping[str, str],
        *,
        tab_id: str | None = None,
        submit_selector: str | None = None,
    ) -> PageSnapshot:
        """Fill non-sensitive form fields in an isolated tab and optionally submit."""
        if not self._config.allow_form_submission:
            raise BrowserSecurityError(
                "Form filling is disabled by browser configuration (allow_form_submission=False)."
            )
        for selector in fields:
            if is_sensitive_form_field(selector):
                raise BrowserSecurityError(
                    f"Sensitive credential or payment selector '{selector}' is blocked."
                )
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                raise BrowserLifecycleError("No browser session is currently running.")
            snapshot = await self._backend.fill_form(
                fields,
                tab_id=tab_id,
                submit_selector=submit_selector,
            )
            validate_and_normalize_url(
                snapshot.final_url,
                allowed_domains=self._config.allowed_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
                allow_unrestricted_domains=self._config.allow_unrestricted_domains,
            )
            return self._enforce_snapshot_sanitization(snapshot)

    async def download_file(
        self,
        url: str,
        dest_path: Path,
        *,
        tab_id: str | None = None,
    ) -> DownloadReceipt:
        """Download an allowed URL safely into a pre-validated destination path."""
        if not self._config.allow_file_transfer:
            raise BrowserSecurityError(
                "Browser file downloads are disabled by configuration (allow_file_transfer=False)."
            )
        safe_url = validate_and_normalize_url(
            url,
            allowed_domains=self._config.allowed_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
            allow_unrestricted_domains=self._config.allow_unrestricted_domains,
        )
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                await self._backend.start()
            return await self._backend.download_file(
                safe_url,
                dest_path,
                tab_id=tab_id,
                max_bytes=self._config.max_download_bytes,
            )

    async def upload_file(
        self,
        selector: str,
        file_path: Path,
        *,
        tab_id: str | None = None,
    ) -> PageSnapshot:
        """Upload a pre-validated local file to a file input inside an active tab."""
        if not self._config.allow_file_transfer:
            raise BrowserSecurityError(
                "Browser file uploads are disabled by configuration (allow_file_transfer=False)."
            )
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                raise BrowserLifecycleError("No browser session is currently running.")
            snapshot = await self._backend.upload_file(
                selector,
                file_path,
                tab_id=tab_id,
            )
            return self._enforce_snapshot_sanitization(snapshot)

    async def inspect_page_elements(
        self,
        *,
        tab_id: str | None = None,
        max_elements: int = 40,
    ) -> dict[str, Any]:
        """Inspect visible interactive DOM elements in an active tab."""
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                raise BrowserLifecycleError("No browser session is currently running.")
            inspect_fn = getattr(self._backend, "inspect_page_elements", None)
            if not callable(inspect_fn):
                raise BrowserLifecycleError(
                    "Active browser backend does not support interactive DOM inspection."
                )
            return await inspect_fn(tab_id=tab_id, max_elements=max_elements)

    async def interact_page(
        self,
        *,
        action: str,
        tab_id: str | None = None,
        selector: str | None = None,
        element_index: int | None = None,
        text: str | None = None,
        key: str | None = None,
        scroll_y: int = 600,
        wait_ms: int = 300,
        submit: bool = False,
    ) -> PageSnapshot:
        """Perform a guarded interactive browser action and return a sanitized snapshot."""
        if action.strip().lower() == "type" and selector and is_sensitive_form_field(selector):
            raise BrowserSecurityError(
                f"Sensitive credential or payment selector '{selector}' is blocked."
            )
        async with self._lock:
            self._ensure_ready()
            if not self._backend.is_running:
                raise BrowserLifecycleError("No browser session is currently running.")
            interact_fn = getattr(self._backend, "interact_page", None)
            if not callable(interact_fn):
                raise BrowserLifecycleError(
                    "Active browser backend does not support interactive page actions."
                )
            snapshot = await interact_fn(
                action=action,
                tab_id=tab_id,
                selector=selector,
                element_index=element_index,
                text=text,
                key=key,
                scroll_y=scroll_y,
                wait_ms=wait_ms,
                submit=submit,
            )
            if snapshot.final_url and snapshot.final_url != "about:blank":
                validate_and_normalize_url(
                    snapshot.final_url,
                    allowed_domains=self._config.allowed_domains,
                    blocked_domains=self._config.blocked_domains,
                    allow_http=self._config.allow_http,
                    allow_unrestricted_domains=self._config.allow_unrestricted_domains,
                )
            return self._enforce_snapshot_sanitization(snapshot)
