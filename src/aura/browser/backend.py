"""Browser backend protocol and isolated Playwright Chromium implementation."""

import asyncio
import hashlib
import logging
import os
import tempfile
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote_plus, urljoin
from uuid import uuid4

from aura.browser.contracts import (
    BrowserConfig,
    BrowserLifecycleError,
    BrowserSecurityError,
    BrowserTabInfo,
    BrowserUnavailableError,
    DownloadReceipt,
    PageSnapshot,
    SearchResultItem,
)
from aura.browser.untrusted import (
    compute_content_digest,
    fence_untrusted_web_content,
    sanitize_untrusted_text,
)
from aura.browser.url_security import (
    extract_domain,
    host_matches_domain,
    is_forbidden_ip_or_local_host,
    is_sensitive_form_field,
    is_url_allowed,
    validate_and_normalize_url,
)

logger = logging.getLogger(__name__)


@runtime_checkable
class BrowserBackend(Protocol):
    """Async automation contract for isolated browser lifecycle, tabs, and actions."""

    @property
    def is_running(self) -> bool: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def list_tabs(self) -> tuple[BrowserTabInfo, ...]: ...

    async def open_tab(self, url: str | None = None) -> BrowserTabInfo: ...

    async def switch_tab(self, tab_id: str) -> BrowserTabInfo: ...

    async def close_tab(self, tab_id: str) -> bool: ...

    async def navigate(
        self,
        url: str,
        *,
        tab_id: str | None = None,
        wait_until: str = "domcontentloaded",
    ) -> PageSnapshot: ...

    async def extract_page(
        self,
        *,
        tab_id: str | None = None,
        selector: str | None = None,
        max_chars: int = 32000,
    ) -> PageSnapshot: ...

    async def search(
        self,
        query: str,
        *,
        max_results: int = 5,
        tab_id: str | None = None,
    ) -> tuple[SearchResultItem, ...]: ...

    async def fill_form(
        self,
        fields: Mapping[str, str],
        *,
        tab_id: str | None = None,
        submit_selector: str | None = None,
    ) -> PageSnapshot: ...

    async def download_file(
        self,
        url: str,
        dest_path: Path,
        *,
        tab_id: str | None = None,
        max_bytes: int = 25 * 1024 * 1024,
    ) -> DownloadReceipt: ...

    async def upload_file(
        self,
        selector: str,
        file_path: Path,
        *,
        tab_id: str | None = None,
    ) -> PageSnapshot: ...


class PlaywrightBrowserBackend:
    """Isolated Playwright Chromium backend with ephemeral context and route filtering."""

    def __init__(self, config: BrowserConfig) -> None:
        self._config = config
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self._pages: dict[str, Any] = {}
        self._created_at: dict[str, datetime] = {}
        self._active_tab_id: str | None = None
        self._running = False

        self._lifecycle_lock = asyncio.Lock()

    @property
    def is_running(self) -> bool:
        return self._running

    async def start(self) -> None:
        """Lazily launch Playwright Chromium inside a fresh ephemeral BrowserContext."""
        async with self._lifecycle_lock:
            if self._running:
                return
            try:
                from playwright.async_api import async_playwright
            except ImportError as exc:
                raise BrowserUnavailableError(
                    "Playwright is not installed. Install with: "
                    "`uv add playwright` and `uv run playwright install chromium`."
                ) from exc

            try:
                self._playwright = await async_playwright().start()
                self._browser = await self._playwright.chromium.launch(
                    headless=self._config.headless,
                    args=[
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-extensions",
                        "--disable-background-networking",
                    ],
                )
                self._context = await self._browser.new_context(
                    accept_downloads=True,
                    ignore_https_errors=False,
                    java_script_enabled=True,
                )
                nav_ms = int(self._config.navigation_timeout_seconds * 1000)
                act_ms = int(self._config.action_timeout_seconds * 1000)
                self._context.set_default_navigation_timeout(nav_ms)
                self._context.set_default_timeout(act_ms)
                await self._context.route("**/*", self._route_guard)
                self._running = True
            except Exception:
                await self._stop_locked()
                raise

    async def _route_guard(self, route: Any) -> None:
        """Abort top-level navigations or redirects targeting disallowed/internal URLs."""
        request = route.request
        url = str(request.url)
        if url in {"about:blank", ""}:
            await route.continue_()
            return
        if request.is_navigation_request():
            ok, _reason = is_url_allowed(
                url,
                allowed_domains=self._config.allowed_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
                allow_unrestricted_domains=self._config.allow_unrestricted_domains,
            )
            if not ok:
                await route.abort("blockedbyclient")
                return
        else:
            if url.lower().startswith(
                ("file:", "javascript:", "ftp:", "vbscript:", "ws:", "wss:", "chrome:", "edge:")
            ):
                await route.abort("blockedbyclient")
                return
            host = extract_domain(url)
            if host:
                forbidden, _reason = is_forbidden_ip_or_local_host(host)
                if forbidden:
                    await route.abort("blockedbyclient")
                    return
                for blocked in self._config.blocked_domains:
                    if host_matches_domain(host, blocked):
                        await route.abort("blockedbyclient")
                        return
        await route.continue_()

    async def stop(self) -> None:
        """Close all tabs, ephemeral context, Chromium process, and Playwright driver."""
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def _stop_locked(self) -> None:
        self._running = False
        self._pages.clear()
        self._created_at.clear()
        self._active_tab_id = None

        for resource, method_name in (
            (self._context, "close"),
            (self._browser, "close"),
            (self._playwright, "stop"),
        ):
            if resource is None:
                continue
            try:
                action = getattr(resource, method_name, None)
                if not callable(action):
                    fallback = "stop" if method_name == "close" else "close"
                    action = getattr(resource, fallback, None)
                if callable(action):
                    await action()
            except Exception as exc:
                if "has been closed" in str(exc).lower():
                    logger.debug("Browser resource already closed during teardown: %s", exc)
                else:
                    logger.warning("Browser resource teardown error: %s", exc)
        self._context = None
        self._browser = None
        self._playwright = None
        await asyncio.sleep(0)
        await asyncio.sleep(0.05)

    def _resolve_page(self, tab_id: str | None) -> tuple[str, Any]:
        if not self._running or self._context is None:
            raise BrowserLifecycleError("Browser session is not running.")
        target_id = tab_id or self._active_tab_id
        if target_id is None or target_id not in self._pages:
            raise BrowserLifecycleError(f"Browser tab '{target_id or '<none>'}' does not exist.")
        return target_id, self._pages[target_id]

    async def list_tabs(self) -> tuple[BrowserTabInfo, ...]:
        if not self._running:
            return ()
        items: list[BrowserTabInfo] = []
        for tab_id, page in self._pages.items():
            title = ""
            try:
                title = str(await page.title())
            except Exception:
                title = ""
            items.append(
                BrowserTabInfo(
                    tab_id=tab_id,
                    url=str(page.url or "about:blank"),
                    title=title,
                    is_active=(tab_id == self._active_tab_id),
                    created_at=self._created_at.get(tab_id, datetime.now(UTC)),
                )
            )
        return tuple(items)

    async def open_tab(self, url: str | None = None) -> BrowserTabInfo:
        if not self._running:
            await self.start()
        if len(self._pages) >= self._config.max_tabs:
            raise BrowserLifecycleError(
                f"Maximum open tab limit ({self._config.max_tabs}) reached."
            )
        safe_url: str | None = None
        if url is not None:
            safe_url = validate_and_normalize_url(
                url,
                allowed_domains=self._config.allowed_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
                allow_unrestricted_domains=self._config.allow_unrestricted_domains,
            )

        page = await self._context.new_page()
        tab_id = f"tab_{uuid4().hex[:8]}"
        self._pages[tab_id] = page
        self._created_at[tab_id] = datetime.now(UTC)
        self._active_tab_id = tab_id

        if safe_url is not None:
            await page.goto(safe_url, wait_until="domcontentloaded")
            final_url = str(page.url)
            validate_and_normalize_url(
                final_url,
                allowed_domains=self._config.allowed_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
                allow_unrestricted_domains=self._config.allow_unrestricted_domains,
            )

        title = str(await page.title())
        return BrowserTabInfo(
            tab_id=tab_id,
            url=str(page.url or "about:blank"),
            title=title,
            is_active=True,
            created_at=self._created_at[tab_id],
        )

    async def switch_tab(self, tab_id: str) -> BrowserTabInfo:
        resolved_id, page = self._resolve_page(tab_id)
        self._active_tab_id = resolved_id
        try:
            await page.bring_to_front()
        except Exception as exc:
            logger.debug(
                "Failed to bring browser tab %s to front: %s",
                resolved_id,
                exc,
            )
        return BrowserTabInfo(
            tab_id=resolved_id,
            url=str(page.url or "about:blank"),
            title=str(await page.title()),
            is_active=True,
            created_at=self._created_at.get(resolved_id, datetime.now(UTC)),
        )

    async def close_tab(self, tab_id: str) -> bool:
        if not self._running or tab_id not in self._pages:
            return False
        page = self._pages.pop(tab_id)
        self._created_at.pop(tab_id, None)
        try:
            await page.close()
        except Exception as exc:
            logger.warning("Failed to close browser tab %s cleanly: %s", tab_id, exc)
        if self._active_tab_id == tab_id:
            self._active_tab_id = next(iter(self._pages), None)
        return True

    async def navigate(
        self,
        url: str,
        *,
        tab_id: str | None = None,
        wait_until: str = "domcontentloaded",
    ) -> PageSnapshot:
        safe_url = validate_and_normalize_url(
            url,
            allowed_domains=self._config.allowed_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
            allow_unrestricted_domains=self._config.allow_unrestricted_domains,
        )
        if not self._running:
            await self.start()
        if tab_id is None and self._active_tab_id is None:
            opened = await self.open_tab()
            tab_id = opened.tab_id

        resolved_id, page = self._resolve_page(tab_id)
        response = await page.goto(safe_url, wait_until=wait_until)
        final_url = str(page.url)
        validate_and_normalize_url(
            final_url,
            allowed_domains=self._config.allowed_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
            allow_unrestricted_domains=self._config.allow_unrestricted_domains,
        )
        status_code = response.status if response is not None else None
        content_type = response.headers.get("content-type") if response is not None else None
        return await self._snapshot_page(
            resolved_id,
            page,
            requested_url=safe_url,
            status_code=status_code,
            content_type=content_type,
            max_chars=self._config.max_page_text_chars,
        )

    async def extract_page(
        self,
        *,
        tab_id: str | None = None,
        selector: str | None = None,
        max_chars: int = 32000,
    ) -> PageSnapshot:
        resolved_id, page = self._resolve_page(tab_id)
        return await self._snapshot_page(
            resolved_id,
            page,
            requested_url=str(page.url),
            selector=selector,
            max_chars=min(max_chars, self._config.max_page_text_chars),
        )

    async def search(
        self,
        query: str,
        *,
        max_results: int = 5,
        tab_id: str | None = None,
    ) -> tuple[SearchResultItem, ...]:
        search_url = self._config.search_engine_url_template.format(query=quote_plus(query.strip()))
        snapshot = await self.navigate(search_url, tab_id=tab_id)
        _resolved_id, page = self._resolve_page(snapshot.tab_id)
        anchors = await page.eval_on_selector_all(
            "a[href]",
            "els => els.map(el => ({"
            "title: (el.innerText || el.textContent || '').trim(), "
            "href: el.getAttribute('href') || ''}))",
        )
        results: list[SearchResultItem] = []
        seen_urls: set[str] = set()
        for entry in anchors:
            raw_href = str(entry.get("href") or "").strip()
            raw_title = str(entry.get("title") or "").strip()
            if not raw_href or not raw_title:
                continue
            resolved_url = urljoin(snapshot.final_url, raw_href)
            ok, _reason = is_url_allowed(
                resolved_url,
                allowed_domains=self._config.allowed_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
                allow_unrestricted_domains=self._config.allow_unrestricted_domains,
            )
            if not ok or resolved_url in seen_urls or resolved_url == snapshot.final_url:
                continue
            seen_urls.add(resolved_url)
            safe_title, _ = sanitize_untrusted_text(raw_title, max_chars=200)
            results.append(
                SearchResultItem(
                    rank=len(results) + 1,
                    title=safe_title or resolved_url,
                    url=resolved_url,
                    domain=extract_domain(resolved_url),
                    snippet="",
                )
            )
            if len(results) >= max_results:
                break
        return tuple(results)

    async def fill_form(
        self,
        fields: Mapping[str, str],
        *,
        tab_id: str | None = None,
        submit_selector: str | None = None,
    ) -> PageSnapshot:
        resolved_id, page = self._resolve_page(tab_id)
        for selector, value in fields.items():
            if is_sensitive_form_field(selector):
                raise BrowserSecurityError(
                    f"Refused to fill sensitive credential/payment field '{selector}'."
                )
            locator = page.locator(selector).first
            input_type = str((await locator.get_attribute("type")) or "").lower()
            if input_type == "password":
                raise BrowserSecurityError(
                    f"Refused to fill password input element matched by '{selector}'."
                )
            dom_hints: list[str] = []
            for attr_name in ("name", "id", "autocomplete", "aria-label", "placeholder"):
                attr_val = await locator.get_attribute(attr_name)
                if attr_val:
                    dom_hints.append(str(attr_val))
            if dom_hints and is_sensitive_form_field(selector, " ".join(dom_hints)):
                raise BrowserSecurityError(
                    f"Refused to fill sensitive credential/payment element matched by '{selector}'."
                )
            await locator.fill(value)

        if submit_selector:
            await page.locator(submit_selector).first.click()
            try:
                await page.wait_for_load_state("domcontentloaded")
            except Exception as exc:
                logger.debug("Form submit load-state wait ended early: %s", exc)

        final_url = str(page.url)
        validate_and_normalize_url(
            final_url,
            allowed_domains=self._config.allowed_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
            allow_unrestricted_domains=self._config.allow_unrestricted_domains,
        )
        return await self._snapshot_page(
            resolved_id,
            page,
            requested_url=final_url,
            max_chars=self._config.max_page_text_chars,
        )

    async def download_file(
        self,
        url: str,
        dest_path: Path,
        *,
        tab_id: str | None = None,
        max_bytes: int = 25 * 1024 * 1024,
    ) -> DownloadReceipt:
        safe_url = validate_and_normalize_url(
            url,
            allowed_domains=self._config.allowed_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
            allow_unrestricted_domains=self._config.allow_unrestricted_domains,
        )
        if not self._running:
            await self.start()
        if tab_id is None and self._active_tab_id is None:
            opened = await self.open_tab()
            tab_id = opened.tab_id
        _resolved_id, page = self._resolve_page(tab_id)

        response = await page.context.request.get(safe_url, max_redirects=0)
        if 300 <= int(response.status) < 400:
            raise BrowserSecurityError(
                f"Download redirect (HTTP {response.status}) is blocked for '{safe_url}'."
            )
        final_url = str(getattr(response, "url", safe_url) or safe_url)
        validate_and_normalize_url(
            final_url,
            allowed_domains=self._config.allowed_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
            allow_unrestricted_domains=self._config.allow_unrestricted_domains,
        )
        if not response.ok:
            raise BrowserLifecycleError(
                f"Download failed with HTTP status {response.status} for '{safe_url}'."
            )
        headers = getattr(response, "headers", None)
        if isinstance(headers, Mapping):
            raw_len = headers.get("content-length") or headers.get("Content-Length")
            if raw_len is not None:
                try:
                    declared_len = int(str(raw_len).strip())
                except ValueError:
                    declared_len = -1
                if declared_len > max_bytes:
                    raise BrowserSecurityError(
                        f"Declared download size ({declared_len} bytes) exceeds "
                        f"max_download_bytes ({max_bytes})."
                    )
        payload = await response.body()
        if len(payload) > max_bytes:
            raise BrowserSecurityError(
                f"Download size ({len(payload)} bytes) exceeds max_download_bytes ({max_bytes})."
            )

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".aura_dl_", dir=str(dest_path.parent))
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            tmp_path.write_bytes(payload)
            os.replace(tmp_path, dest_path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

        digest = hashlib.sha256(payload).hexdigest()
        return DownloadReceipt(
            url=safe_url,
            suggested_filename=dest_path.name,
            saved_path=str(dest_path),
            size_bytes=len(payload),
            sha256=digest,
        )

    async def upload_file(
        self,
        selector: str,
        file_path: Path,
        *,
        tab_id: str | None = None,
    ) -> PageSnapshot:
        resolved_id, page = self._resolve_page(tab_id)
        await page.locator(selector).first.set_input_files(str(file_path))
        return await self._snapshot_page(
            resolved_id,
            page,
            requested_url=str(page.url),
            max_chars=self._config.max_page_text_chars,
        )

    async def _snapshot_page(
        self,
        tab_id: str,
        page: Any,
        *,
        requested_url: str,
        selector: str | None = None,
        status_code: int | None = None,
        content_type: str | None = None,
        max_chars: int = 32000,
    ) -> PageSnapshot:
        final_url = str(page.url or requested_url)
        raw_title = str(await page.title())
        if selector:
            raw_text = str(await page.locator(selector).first.inner_text())
        else:
            raw_text = str(await page.inner_text("body"))
        safe_title, title_warnings = sanitize_untrusted_text(raw_title, max_chars=300)
        safe_text, text_warnings = sanitize_untrusted_text(raw_text, max_chars=max_chars)
        warnings = tuple(dict.fromkeys((*title_warnings, *text_warnings)))
        return PageSnapshot(
            tab_id=tab_id,
            url=requested_url,
            final_url=final_url,
            title=safe_title,
            status_code=status_code,
            content_type=content_type,
            text=safe_text,
            fenced_text=fence_untrusted_web_content(safe_text, source_url=final_url),
            text_digest=compute_content_digest(safe_text),
            extracted_at=datetime.now(UTC),
            injection_warnings=warnings,
        )

    async def inspect_page_elements(
        self,
        *,
        tab_id: str | None = None,
        max_elements: int = 40,
    ) -> dict[str, Any]:
        """Return a compact, sanitized list of visible interactive DOM elements."""
        target_id, page = self._resolve_page(tab_id)
        limit = max(1, min(int(max_elements), 80))
        js = r"""
        (limit) => {
            document.querySelectorAll('[data-aura-idx]').forEach((el) => {
                el.removeAttribute('data-aura-idx');
            });
            const sel = [
                'a[href]', 'button', 'input', 'textarea', 'select',
                '[role="button"]', '[role="link"]', '[role="textbox"]',
                '[role="searchbox"]', '[role="combobox"]', '[role="tab"]',
                '[role="menuitem"]', '[role="checkbox"]', '[role="switch"]',
                '[contenteditable="true"]', 'video', 'audio'
            ].join(',');
            const nodes = Array.from(document.querySelectorAll(sel));
            const out = [];
            let total = 0;
            for (const el of nodes) {
                const style = window.getComputedStyle(el);
                if (!style || style.display === 'none' || style.visibility === 'hidden') {
                    continue;
                }
                const rect = el.getBoundingClientRect();
                if (rect.width <= 1 || rect.height <= 1) {
                    continue;
                }
                total += 1;
                if (out.length >= limit) {
                    continue;
                }
                const idx = out.length + 1;
                el.setAttribute('data-aura-idx', String(idx));
                const tag = (el.tagName || '').toLowerCase();
                const inputType =
                    tag === 'input' ? (el.getAttribute('type') || 'text').toLowerCase() : '';
                const isPassword = inputType === 'password';
                const label = (
                    el.getAttribute('aria-label')
                    || el.getAttribute('title')
                    || el.getAttribute('placeholder')
                    || el.innerText
                    || el.textContent
                    || ''
                ).replace(/\s+/g, ' ').trim().slice(0, 140);
                const rawVal =
                    !isPassword && typeof el.value === 'string' ? el.value.slice(0, 80) : '';
                const href = tag === 'a' ? (el.getAttribute('href') || '').slice(0, 200) : '';
                out.push({
                    index: idx,
                    tag: tag,
                    role: (el.getAttribute('role') || inputType || tag).slice(0, 40),
                    label: label,
                    selector: `[data-aura-idx="${idx}"]`,
                    value_preview: rawVal,
                    href: href,
                    disabled: Boolean(el.disabled || el.getAttribute('aria-disabled') === 'true'),
                });
            }
            return { elements: out, total_found: total };
        }
        """
        raw = await page.evaluate(js, limit)
        raw_title = str(await page.title())
        safe_title, title_warnings = sanitize_untrusted_text(raw_title, max_chars=240)
        raw_elements = raw.get("elements", []) if isinstance(raw, dict) else []
        total_found = (
            int(raw.get("total_found", len(raw_elements)))
            if isinstance(raw, dict)
            else len(raw_elements)
        )
        warnings: list[str] = list(title_warnings)
        sanitized_elements: list[dict[str, Any]] = []
        for item in raw_elements:
            if not isinstance(item, dict):
                continue
            safe_label, w1 = sanitize_untrusted_text(str(item.get("label") or ""), max_chars=160)
            safe_val, w2 = sanitize_untrusted_text(
                str(item.get("value_preview") or ""),
                max_chars=100,
            )
            warnings.extend(w1)
            warnings.extend(w2)
            sanitized_elements.append(
                {
                    "index": int(item.get("index") or (len(sanitized_elements) + 1)),
                    "tag": str(item.get("tag") or "")[:32],
                    "role": str(item.get("role") or "")[:40],
                    "label": safe_label,
                    "selector": str(item.get("selector") or "")[:120],
                    "value_preview": safe_val,
                    "href": str(item.get("href") or "")[:200],
                    "disabled": bool(item.get("disabled", False)),
                }
            )
        return {
            "tab_id": target_id,
            "url": str(page.url or "about:blank"),
            "title": safe_title,
            "elements": sanitized_elements,
            "total_found": total_found,
            "truncated": total_found > len(sanitized_elements),
            "injection_warnings": list(dict.fromkeys(warnings)),
        }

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
        """Execute a universal interactive action on an open browser tab."""
        target_id, page = self._resolve_page(tab_id)
        act = action.strip().lower()
        resolved_selector = (
            f'[data-aura-idx="{int(element_index)}"]'
            if element_index is not None
            else (selector.strip() if selector else None)
        )

        def _get_locator() -> Any:
            if resolved_selector:
                return page.locator(resolved_selector).first
            if text and act in {"click", "double_click"}:
                return page.get_by_text(text, exact=False).first
            return None

        if act == "click":
            loc = _get_locator()
            if loc is None:
                raise BrowserLifecycleError(
                    "Action 'click' requires element_index, selector, or text."
                )
            await loc.click()
        elif act == "double_click":
            loc = _get_locator()
            if loc is None:
                raise BrowserLifecycleError(
                    "Action 'double_click' requires element_index, selector, or text."
                )
            await loc.dblclick()
        elif act == "type":
            if text is None:
                raise BrowserLifecycleError("Action 'type' requires a non-null text value.")
            loc = _get_locator()
            if loc is not None:
                await loc.click()
                await loc.fill(text)
            else:
                await page.keyboard.type(text)
            if submit:
                await page.keyboard.press("Enter")
        elif act == "press_key":
            if not key or not key.strip():
                raise BrowserLifecycleError("Action 'press_key' requires a non-empty key value.")
            loc = _get_locator()
            if loc is not None:
                await loc.click()
            await page.keyboard.press(key.strip())
        elif act == "scroll":
            await page.mouse.wheel(0, int(scroll_y))
        elif act == "wait":
            await page.wait_for_timeout(max(50, min(int(wait_ms), 10000)))
        elif act == "back":
            await page.go_back(wait_until="domcontentloaded")
        elif act == "forward":
            await page.go_forward(wait_until="domcontentloaded")
        elif act == "reload":
            await page.reload(wait_until="domcontentloaded")
        else:
            raise BrowserLifecycleError(f"Unsupported browser_interact action: '{action}'.")

        if act != "wait":
            settle_ms = max(0, min(int(wait_ms), 1500))
            if settle_ms > 0:
                await page.wait_for_timeout(settle_ms)

        return await self._snapshot_page(
            target_id,
            page,
            requested_url=str(page.url or "about:blank"),
            max_chars=min(self._config.max_page_text_chars, 4000),
        )
