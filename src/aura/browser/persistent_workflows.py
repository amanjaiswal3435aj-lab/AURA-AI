"""Section 6 Pillar 2: Authenticated persistent-profile browser workflows."""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from lxml import html as lxml_html
from pydantic import BaseModel, ConfigDict, Field

from aura.browser.contracts import (
    UNTRUSTED_WEB_NOTICE,
    BrowserConfig,
    BrowserLifecycleError,
    BrowserSecurityError,
    BrowserUnavailableError,
    normalize_domain_pattern,
)
from aura.browser.untrusted import (
    compute_content_digest,
    extract_visible_text_from_html,
    fence_untrusted_web_content,
    sanitize_untrusted_text,
)
from aura.browser.url_security import (
    extract_domain,
    is_sensitive_form_field,
    is_url_allowed,
    validate_and_normalize_url,
)

logger = logging.getLogger("aura.browser.persistent_workflows")

_PROFILE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,47}$")
_REGISTRY_FILENAME = "profiles_registry.json"
_STATE_FILENAME = "workflow_state.json"

_PRICE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?:USD|EUR|GBP|INR|US\$|RS\.?|[$€£₹])\s*(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)\s*(?:USD|EUR|GBP|INR)", re.IGNORECASE
    ),
)

_CURRENCY_HINTS: tuple[tuple[str, str], ...] = (
    ("₹", "INR"),
    ("INR", "INR"),
    ("RS.", "INR"),
    ("€", "EUR"),
    ("EUR", "EUR"),
    ("£", "GBP"),
    ("GBP", "GBP"),
    ("$", "USD"),
    ("USD", "USD"),
)

_PACKAGE_STATUS_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("delivered", ("delivered", "left at front door", "signed by")),
    ("out_for_delivery", ("out for delivery", "with delivery courier")),
    ("exception", ("delivery exception", "undeliverable", "held at customs", "returned to sender")),
    ("delayed", ("delayed", "rescheduled", "weather delay")),
    ("in_transit", ("in transit", "arrived at facility", "departed facility", "shipped")),
    ("label_created", ("label created", "shipment information received", "order placed")),
)

_FLIGHT_STATUS_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("cancelled", ("cancelled", "canceled")),
    ("diverted", ("diverted",)),
    ("arrived", ("landed", "arrived", "at gate")),
    ("departed", ("in air", "en route", "departed", "airborne")),
    ("boarding", ("boarding", "now boarding", "final call")),
    ("delayed", ("delayed", "estimated departure")),
    ("on_time", ("on time", "scheduled")),
)

_ETA_RE = re.compile(
    r"(?:eta|estimated(?:\s+delivery|\s+arrival)?|expected|arriving|departs?)"
    r"[:\s-]+([A-Za-z0-9,:/\-\s]{4,48})",
    re.IGNORECASE,
)


class WorkflowKind(StrEnum):
    """Supported Section 6 persistent browser workflow types."""

    FORM_FILL = "form_fill"
    TRACK_STATUS = "track_status"
    PRICE_MONITOR = "price_monitor"
    DASHBOARD_EXPORT = "dashboard_export"


class PersistentProfileRecord(BaseModel):
    """Metadata and approval boundary for one isolated persistent browser profile."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_name: str = Field(min_length=1, max_length=48)
    profile_dir: str
    approved: bool = False
    approved_domains: tuple[str, ...] = ()
    description: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    approved_at: datetime | None = None
    last_used_at: datetime | None = None


class CapturedPageData(BaseModel):
    """Raw capture returned by a PersistentBrowserDriver before engine sanitization."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    final_url: str
    title: str = ""
    html: str = ""
    text: str = ""
    selector_values: dict[str, str] = Field(default_factory=dict)


class FormFieldSpec(BaseModel):
    """One non-sensitive form field entry to populate during a repetitive form workflow."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    selector: str = Field(min_length=1, max_length=200)
    value: str = Field(max_length=4000)
    field_name: str = Field(default="", max_length=120)
    redact_in_preview: bool = False


class FormWorkflowResult(BaseModel):
    """Outcome of a repetitive web form workflow inside a persistent browser profile."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_name: str
    url: str
    final_url: str
    dry_run: bool
    submitted: bool
    fields_planned: int = Field(ge=0)
    fields_filled: int = Field(ge=0)
    field_previews: dict[str, str] = Field(default_factory=dict)
    page_title: str = ""
    fenced_snapshot: str = ""
    injection_warnings: tuple[str, ...] = ()
    untrusted_notice: str = UNTRUSTED_WEB_NOTICE


class TrackingStatusResult(BaseModel):
    """Structured package or flight status parsed from an authenticated tracking page."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_name: str
    kind: Literal["package", "flight"]
    tracking_id: str
    url: str
    final_url: str
    status: str
    previous_status: str | None = None
    status_changed: bool = False
    eta_text: str = ""
    location_text: str = ""
    summary: str = ""
    fenced_excerpt: str = ""
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    injection_warnings: tuple[str, ...] = ()


class PriceCheckResult(BaseModel):
    """Price-drop monitoring result with persisted historical comparison."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_name: str
    item_id: str
    item_name: str
    url: str
    final_url: str
    currency: str
    current_price: float = Field(ge=0.0)
    previous_price: float | None = None
    lowest_price: float = Field(ge=0.0)
    target_price: float | None = None
    delta: float | None = None
    delta_percent: float | None = None
    price_dropped: bool = False
    target_met: bool = False
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    fenced_excerpt: str = ""


class DashboardExportResult(BaseModel):
    """Verified receipt for a dashboard export written inside approved output roots."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_name: str
    url: str
    final_url: str
    export_format: Literal["csv", "json", "markdown", "screenshot", "pdf"]
    output_path: str
    size_bytes: int = Field(ge=0)
    sha256: str = Field(min_length=64, max_length=64)
    row_count: int = Field(default=0, ge=0)
    column_count: int = Field(default=0, ge=0)
    exported_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


@runtime_checkable
class PersistentBrowserDriver(Protocol):
    """Async contract for an isolated persistent-profile browser session driver."""

    async def open_profile(
        self,
        profile_dir: Path,
        *,
        allowed_domains: frozenset[str],
        blocked_domains: frozenset[str],
        allow_http: bool,
    ) -> None:
        """Open an isolated persistent browser context for profile_dir."""
        ...

    async def close(self) -> None:
        """Close the active persistent browser context cleanly."""
        ...

    async def visit_and_capture(
        self,
        url: str,
        *,
        selectors: Sequence[str] = (),
        wait_selector: str | None = None,
    ) -> CapturedPageData:
        """Navigate to url and return HTML, text, and requested selector texts."""
        ...

    async def fill_and_submit(
        self,
        url: str,
        fields: Sequence[FormFieldSpec],
        *,
        submit_selector: str | None = None,
    ) -> CapturedPageData:
        """Navigate to url, fill specified fields, optionally submit, and capture page."""
        ...

    async def capture_binary_export(
        self,
        url: str,
        *,
        export_format: Literal["screenshot", "pdf"],
        destination: Path,
        wait_selector: str | None = None,
    ) -> str:
        """Navigate to url, render screenshot or PDF to destination, return final URL."""
        ...


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Persist UTF-8 JSON atomically inside path.parent."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".aura_prof_", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def validate_profile_name(profile_name: str) -> str:
    """Validate an isolated browser profile identifier against traversal and control chars."""
    cleaned = (profile_name or "").strip()
    if not _PROFILE_NAME_RE.fullmatch(cleaned):
        raise BrowserSecurityError(
            "Invalid profile_name: use 1-48 ASCII letters, digits, hyphens, or underscores "
            "starting with an alphanumeric character."
        )
    return cleaned


class PersistentProfileStore:
    """Manages isolated, user-approved Playwright profile directories inside profiles_root."""

    def __init__(self, profiles_root: str | Path) -> None:
        self._root = Path(profiles_root).expanduser().resolve()
        self._root.mkdir(parents=True, exist_ok=True)
        self._registry_path = self._root / _REGISTRY_FILENAME

    @property
    def profiles_root(self) -> Path:
        """Return the resolved root directory containing all isolated profiles."""
        return self._root

    def _load_registry(self) -> dict[str, dict[str, Any]]:
        if not self._registry_path.is_file():
            return {}
        try:
            raw = json.loads(self._registry_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Failed reading profile registry '%s': %s", self._registry_path, exc)
            return {}
        return raw if isinstance(raw, dict) else {}

    def _save_registry(self, records: Mapping[str, PersistentProfileRecord]) -> None:
        payload = {name: rec.model_dump(mode="json") for name, rec in sorted(records.items())}
        _atomic_write_json(self._registry_path, payload)

    def _all_records(self) -> dict[str, PersistentProfileRecord]:
        raw = self._load_registry()
        parsed: dict[str, PersistentProfileRecord] = {}
        for name, item in raw.items():
            if not isinstance(item, dict):
                continue
            try:
                rec = PersistentProfileRecord.model_validate(item)
                parsed[rec.profile_name] = rec
            except Exception as exc:
                logger.warning("Skipping corrupt profile entry '%s': %s", name, exc)
        return parsed

    def _resolve_profile_dir(self, profile_name: str) -> Path:
        safe_name = validate_profile_name(profile_name)
        candidate = (self._root / safe_name).resolve()
        if not candidate.is_relative_to(self._root) or candidate == self._root:
            raise BrowserSecurityError(
                f"Resolved profile directory '{candidate}' escapes profiles_root."
            )
        return candidate

    def create_profile(
        self,
        profile_name: str,
        *,
        approved_domains: Sequence[str] = (),
        description: str = "",
        approved: bool = False,
    ) -> PersistentProfileRecord:
        """Create or update an isolated profile directory (unapproved by default)."""
        safe_name = validate_profile_name(profile_name)
        profile_dir = self._resolve_profile_dir(safe_name)
        profile_dir.mkdir(parents=True, exist_ok=True)
        (profile_dir / "user_data").mkdir(exist_ok=True)

        domains = tuple(
            sorted(
                {norm for raw in approved_domains if (norm := normalize_domain_pattern(str(raw)))}
            )
        )
        now = datetime.now(UTC)
        records = self._all_records()
        existing = records.get(safe_name)
        record = PersistentProfileRecord(
            profile_name=safe_name,
            profile_dir=str(profile_dir / "user_data"),
            approved=bool(approved),
            approved_domains=domains,
            description=description.strip()[:240],
            created_at=existing.created_at if existing is not None else now,
            approved_at=now if approved else None,
            last_used_at=existing.last_used_at if existing is not None else None,
        )
        records[safe_name] = record
        self._save_registry(records)
        return record

    def approve_profile(
        self,
        profile_name: str,
        *,
        approved_domains: Sequence[str] | None = None,
    ) -> PersistentProfileRecord:
        """Mark an existing isolated profile as user-approved for authenticated workflows."""
        safe_name = validate_profile_name(profile_name)
        records = self._all_records()
        existing = records.get(safe_name)
        if existing is None:
            raise BrowserSecurityError(f"Persistent profile '{safe_name}' does not exist.")
        domains = (
            tuple(
                sorted(
                    {
                        norm
                        for raw in approved_domains
                        if (norm := normalize_domain_pattern(str(raw)))
                    }
                )
            )
            if approved_domains is not None
            else existing.approved_domains
        )
        updated = existing.model_copy(
            update={
                "approved": True,
                "approved_domains": domains,
                "approved_at": datetime.now(UTC),
            }
        )
        records[safe_name] = updated
        self._save_registry(records)
        return updated

    def revoke_profile(self, profile_name: str) -> PersistentProfileRecord:
        """Revoke approval for an isolated profile without deleting local state."""
        safe_name = validate_profile_name(profile_name)
        records = self._all_records()
        existing = records.get(safe_name)
        if existing is None:
            raise BrowserSecurityError(f"Persistent profile '{safe_name}' does not exist.")
        updated = existing.model_copy(update={"approved": False, "approved_at": None})
        records[safe_name] = updated
        self._save_registry(records)
        return updated

    def delete_profile(self, profile_name: str) -> bool:
        """Delete an isolated profile directory and remove its registry metadata."""
        safe_name = validate_profile_name(profile_name)
        records = self._all_records()
        existed = safe_name in records
        records.pop(safe_name, None)
        self._save_registry(records)
        profile_root = self._resolve_profile_dir(safe_name)
        if profile_root.exists():
            shutil.rmtree(profile_root)
            return True
        return existed

    def get_profile(self, profile_name: str) -> PersistentProfileRecord | None:
        """Return metadata for a registered profile or None if absent."""
        safe_name = validate_profile_name(profile_name)
        return self._all_records().get(safe_name)

    def list_profiles(self) -> tuple[PersistentProfileRecord, ...]:
        """List all registered isolated profiles in deterministic name order."""
        records = self._all_records()
        return tuple(records[name] for name in sorted(records))

    def require_approved_profile(self, profile_name: str) -> PersistentProfileRecord:
        """Fail closed unless profile exists, is contained in root, and is user-approved."""
        safe_name = validate_profile_name(profile_name)
        record = self.get_profile(safe_name)
        if record is None:
            raise BrowserSecurityError(f"Persistent profile '{safe_name}' is not registered.")
        if not record.approved:
            raise BrowserSecurityError(f"Persistent profile '{safe_name}' is not user-approved.")
        resolved_dir = Path(record.profile_dir).expanduser().resolve()
        if not resolved_dir.is_relative_to(self._root):
            raise BrowserSecurityError(
                f"Persistent profile '{safe_name}' directory escapes profiles_root."
            )
        resolved_dir.mkdir(parents=True, exist_ok=True)
        return record

    def touch_last_used(self, profile_name: str) -> None:
        """Update last_used_at timestamp for an active profile."""
        safe_name = validate_profile_name(profile_name)
        records = self._all_records()
        existing = records.get(safe_name)
        if existing is None:
            return
        records[safe_name] = existing.model_copy(update={"last_used_at": datetime.now(UTC)})
        self._save_registry(records)

    def load_workflow_state(self, profile_name: str) -> dict[str, Any]:
        """Load persisted tracking and price history JSON scoped to profile_name."""
        state_path = self._resolve_profile_dir(profile_name) / _STATE_FILENAME
        if not state_path.is_file():
            return {"tracking": {}, "prices": {}}
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("Failed reading workflow state '%s': %s", state_path, exc)
            return {"tracking": {}, "prices": {}}
        if not isinstance(raw, dict):
            return {"tracking": {}, "prices": {}}
        raw.setdefault("tracking", {})
        raw.setdefault("prices", {})
        return raw

    def save_workflow_state(self, profile_name: str, state: Mapping[str, Any]) -> None:
        """Atomically persist tracking and price history scoped to profile_name."""
        state_path = self._resolve_profile_dir(profile_name) / _STATE_FILENAME
        _atomic_write_json(state_path, state)


class PlaywrightPersistentDriver:
    """Real Playwright driver launching Chromium with an isolated user_data_dir."""

    def __init__(self, config: BrowserConfig) -> None:
        self._config = config
        self._playwright: Any = None
        self._context: Any = None
        self._allowed_domains: frozenset[str] = frozenset()
        self._blocked_domains: frozenset[str] = frozenset()
        self._allow_http: bool = False

    async def _route_guard(self, route: Any) -> None:
        req_url = str(getattr(route.request, "url", "") or "")
        if req_url in {"about:blank", ""}:
            await route.continue_()
            return
        ok, _reason = is_url_allowed(
            req_url,
            allowed_domains=self._allowed_domains,
            blocked_domains=self._blocked_domains,
            allow_http=self._allow_http,
        )
        if not ok:
            await route.abort("blockedbyclient")
            return
        await route.continue_()

    async def open_profile(
        self,
        profile_dir: Path,
        *,
        allowed_domains: frozenset[str],
        blocked_domains: frozenset[str],
        allow_http: bool,
    ) -> None:
        self._allowed_domains = allowed_domains
        self._blocked_domains = blocked_domains
        self._allow_http = allow_http
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise BrowserUnavailableError(
                "Playwright is not installed in this environment."
            ) from exc

        try:
            self._playwright = await async_playwright().start()
            self._context = await self._playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_dir),
                headless=self._config.headless,
                accept_downloads=True,
            )
            await self._context.route("**/*", self._route_guard)
        except Exception as exc:
            await self.close()
            raise BrowserUnavailableError(
                f"Failed to launch persistent Chromium profile: {exc}"
            ) from exc
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        had_resource = self._context is not None or self._playwright is not None
        if self._context is not None:
            try:
                await self._context.close()
            except Exception as exc:
                logger.warning("Error closing persistent browser context: %s", exc)
            self._context = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception as exc:
                logger.warning("Error stopping Playwright runtime: %s", exc)
            self._playwright = None
        if had_resource:
            await asyncio.sleep(0)

    async def _active_page(self) -> Any:
        if self._context is None:
            raise BrowserLifecycleError("Persistent browser profile is not open.")
        pages = list(self._context.pages)
        return pages[0] if pages else await self._context.new_page()

    async def visit_and_capture(
        self,
        url: str,
        *,
        selectors: Sequence[str] = (),
        wait_selector: str | None = None,
    ) -> CapturedPageData:
        page = await self._active_page()
        timeout_ms = int(self._config.navigation_timeout_seconds * 1000)
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
        if wait_selector:
            await page.wait_for_selector(
                wait_selector,
                timeout=int(self._config.action_timeout_seconds * 1000),
            )
        selector_values: dict[str, str] = {}
        for sel in selectors:
            try:
                locator = page.locator(sel).first
                if await locator.count() > 0:
                    selector_values[sel] = (await locator.inner_text()).strip()
            except Exception as exc:
                logger.warning("Selector extraction skipped for '%s': %s", sel, exc)
        return CapturedPageData(
            url=url,
            final_url=str(page.url),
            title=str(await page.title()),
            html=str(await page.content()),
            text=str(await page.inner_text("body")),
            selector_values=selector_values,
        )

    async def fill_and_submit(
        self,
        url: str,
        fields: Sequence[FormFieldSpec],
        *,
        submit_selector: str | None = None,
    ) -> CapturedPageData:
        page = await self._active_page()
        nav_ms = int(self._config.navigation_timeout_seconds * 1000)
        act_ms = int(self._config.action_timeout_seconds * 1000)
        await page.goto(url, wait_until="domcontentloaded", timeout=nav_ms)
        for field in fields:
            locator = page.locator(field.selector).first
            await locator.fill(field.value, timeout=act_ms)
        if submit_selector:
            await page.locator(submit_selector).first.click(timeout=act_ms)
            await page.wait_for_load_state("domcontentloaded", timeout=nav_ms)
        return CapturedPageData(
            url=url,
            final_url=str(page.url),
            title=str(await page.title()),
            html=str(await page.content()),
            text=str(await page.inner_text("body")),
        )

    async def capture_binary_export(
        self,
        url: str,
        *,
        export_format: Literal["screenshot", "pdf"],
        destination: Path,
        wait_selector: str | None = None,
    ) -> str:
        page = await self._active_page()
        nav_ms = int(self._config.navigation_timeout_seconds * 1000)
        await page.goto(url, wait_until="domcontentloaded", timeout=nav_ms)
        if wait_selector:
            await page.wait_for_selector(
                wait_selector,
                timeout=int(self._config.action_timeout_seconds * 1000),
            )
        if export_format == "screenshot":
            await page.screenshot(path=str(destination), full_page=True)
        else:
            await page.pdf(path=str(destination))
        return str(page.url)


def _extract_price(text: str, preferred_currency: str | None = None) -> tuple[float, str]:
    """Parse the first monetary price and currency symbol/code from text."""
    cleaned = " ".join((text or "").split())
    currency = (preferred_currency or "").strip().upper()
    if not currency:
        upper = cleaned.upper()
        for token, code in _CURRENCY_HINTS:
            if token in cleaned or token in upper:
                currency = code
                break
    currency = currency or "USD"

    for pattern in _PRICE_PATTERNS:
        match = pattern.search(cleaned)
        if match:
            raw_num = match.group(1).replace(",", "")
            return float(raw_num), currency

    plain_num = re.search(r"\b(\d+(?:,\d{3})*(?:\.\d{1,2})?)\b", cleaned)
    if plain_num:
        return float(plain_num.group(1).replace(",", "")), currency

    raise ValueError("Could not extract a numeric price from the target page content.")


def _classify_tracking_status(text: str, kind: Literal["package", "flight"]) -> str:
    lowered = (text or "").lower()
    rules = _PACKAGE_STATUS_RULES if kind == "package" else _FLIGHT_STATUS_RULES
    for status_label, keywords in rules:
        if any(keyword in lowered for keyword in keywords):
            return status_label
    return "unknown"


def _select_tables(doc: Any, table_selector: str | None) -> list[Any]:
    """Select HTML <table> elements using zero-dependency CSS/XPath matching."""
    cleaned = (table_selector or "").strip()
    if not cleaned:
        return list(doc.xpath("//table"))
    if cleaned.startswith(("/", ".//")):
        return [el for el in doc.xpath(cleaned) if getattr(el, "tag", None) is not None]

    sel = cleaned
    if sel.lower().startswith("table") and len(sel) > 5 and sel[5] in "#.[":
        sel = sel[5:]
    elif sel.lower() == "table":
        return list(doc.xpath("//table"))

    all_tables = list(doc.xpath("//table"))
    if sel.startswith("#"):
        target_id = sel[1:].strip()
        direct = [t for t in all_tables if t.get("id") == target_id]
        if direct:
            return direct
        containers = [el for el in doc.xpath("//*[@id]") if el.get("id") == target_id]
        nested: list[Any] = []
        for container in containers:
            nested.extend(container.xpath(".//table"))
        return nested

    if sel.startswith("."):
        target_cls = sel[1:].strip()
        direct = [t for t in all_tables if target_cls in (t.get("class") or "").split()]
        if direct:
            return direct
        containers = [
            el for el in doc.xpath("//*[@class]") if target_cls in (el.get("class") or "").split()
        ]
        nested = []
        for container in containers:
            nested.extend(container.xpath(".//table"))
        return nested

    attr_match = re.fullmatch(r"\[([a-zA-Z0-9_:-]+)\s*=\s*['\"]?([^'\"\]]+)['\"]?\]", sel)
    if attr_match:
        attr_name, attr_val = attr_match.group(1), attr_match.group(2)
        return [t for t in all_tables if t.get(attr_name) == attr_val]

    return all_tables


def _extract_html_tables(
    raw_html: str,
    *,
    table_selector: str | None = None,
) -> tuple[list[str], list[list[str]]]:
    """Extract normalized (headers, rows) from the first matching HTML table."""
    if not (raw_html or "").strip():
        return [], []
    doc = lxml_html.fromstring(raw_html)
    tables = _select_tables(doc, table_selector)
    if not tables:
        return [], []

    table = tables[0]
    raw_rows: list[list[str]] = []
    headers: list[str] = []

    for tr in table.xpath(".//tr"):
        th_cells = [" ".join(c.text_content().split()) for c in tr.xpath("./th")]
        td_cells = [" ".join(c.text_content().split()) for c in tr.xpath("./td")]
        if th_cells and not headers and not td_cells:
            headers = th_cells
        elif td_cells:
            raw_rows.append(td_cells)
        elif th_cells:
            raw_rows.append(th_cells)

    if not headers and raw_rows:
        headers = raw_rows[0]
        raw_rows = raw_rows[1:]

    col_count = max([len(headers), *(len(r) for r in raw_rows)], default=0)
    if col_count == 0:
        return [], []
    if len(headers) < col_count:
        headers.extend(f"col_{i}" for i in range(len(headers) + 1, col_count + 1))

    normalized_rows = [row[:col_count] + [""] * max(0, col_count - len(row)) for row in raw_rows]
    return headers, normalized_rows


def _validate_export_destination(
    output_path: str | Path,
    *,
    allowed_roots: Sequence[str | Path],
) -> Path:
    if not allowed_roots:
        raise BrowserSecurityError(
            "Dashboard export denied because no approved output directories are configured."
        )
    dest = Path(output_path).expanduser().resolve()
    roots = [Path(r).expanduser().resolve() for r in allowed_roots]
    if not any(dest.is_relative_to(root) for root in roots):
        raise BrowserSecurityError(
            f"Export path '{dest}' is outside configured approved directories."
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    return dest


class PersistentBrowserWorkflowEngine:
    """Runs authenticated form, tracking, price, and export workflows in isolated profiles."""

    def __init__(
        self,
        config: BrowserConfig,
        profile_store: PersistentProfileStore,
        *,
        allowed_export_roots: Sequence[str | Path] = (),
        driver_factory: Any | None = None,
    ) -> None:
        self._config = config
        self._store = profile_store
        self._allowed_export_roots = tuple(
            Path(r).expanduser().resolve() for r in allowed_export_roots
        )
        self._driver_factory = driver_factory or (lambda: PlaywrightPersistentDriver(config))

    @property
    def profile_store(self) -> PersistentProfileStore:
        """Return the isolated persistent profile registry store."""
        return self._store

    def _effective_domains(self, profile: PersistentProfileRecord) -> frozenset[str]:
        global_allowed = self._config.allowed_domains
        profile_allowed = frozenset(profile.approved_domains)
        if not global_allowed:
            raise BrowserSecurityError(
                "Persistent workflow denied because no browser_allowed_domains are configured."
            )
        if not profile_allowed:
            return global_allowed
        # Intersection enforces both global BrowserConfig and profile-specific domain scope
        effective = {
            dom
            for dom in profile_allowed
            if is_url_allowed(
                f"https://{dom}/",
                allowed_domains=global_allowed,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
            )[0]
        }
        if not effective:
            raise BrowserSecurityError(
                f"Profile '{profile.profile_name}' has no approved_domains permitted by policy."
            )
        return frozenset(effective)

    def _validate_profile_url(
        self,
        raw_url: str,
        profile: PersistentProfileRecord,
    ) -> tuple[str, frozenset[str]]:
        effective_domains = self._effective_domains(profile)
        normalized = validate_and_normalize_url(
            raw_url,
            allowed_domains=effective_domains,
            blocked_domains=self._config.blocked_domains,
            allow_http=self._config.allow_http,
        )
        return normalized, effective_domains

    def _sanitize_capture(self, capture: CapturedPageData) -> tuple[str, str, tuple[str, ...]]:
        if capture.html.strip():
            title, text, warnings = extract_visible_text_from_html(
                capture.html,
                max_chars=self._config.max_page_text_chars,
            )
            return title or capture.title, text, warnings
        text, warnings = sanitize_untrusted_text(
            capture.text,
            max_chars=self._config.max_page_text_chars,
        )
        return capture.title or extract_domain(capture.final_url), text, warnings

    async def run_form_workflow(
        self,
        profile_name: str,
        url: str,
        fields: Sequence[FormFieldSpec],
        *,
        submit_selector: str | None = None,
        dry_run: bool = True,
    ) -> FormWorkflowResult:
        """Preview or execute a repetitive web form fill using an approved persistent profile."""
        profile = self._store.require_approved_profile(profile_name)
        normalized_url, effective_domains = self._validate_profile_url(url, profile)

        if not fields:
            raise ValueError("Form workflow requires at least one FormFieldSpec.")

        previews: dict[str, str] = {}
        for field in fields:
            if is_sensitive_form_field(field.selector, field.field_name):
                raise BrowserSecurityError(
                    f"Sensitive form field '{field.selector}' is blocked by policy."
                )
            key = field.field_name or field.selector
            if field.redact_in_preview:
                previews[key] = "[REDACTED]"
            else:
                val = field.value
                previews[key] = val if len(val) <= 60 else val[:57] + "..."

        if submit_selector and not dry_run and not self._config.allow_form_submission:
            raise BrowserSecurityError(
                "Form submission is disabled by policy (allow_form_submission=False)."
            )

        if dry_run:
            return FormWorkflowResult(
                profile_name=profile.profile_name,
                url=normalized_url,
                final_url=normalized_url,
                dry_run=True,
                submitted=False,
                fields_planned=len(fields),
                fields_filled=0,
                field_previews=previews,
            )

        driver: PersistentBrowserDriver = self._driver_factory()
        try:
            await driver.open_profile(
                Path(profile.profile_dir),
                allowed_domains=effective_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
            )
            capture = await driver.fill_and_submit(
                normalized_url,
                fields,
                submit_selector=submit_selector,
            )
            final_url = validate_and_normalize_url(
                capture.final_url,
                allowed_domains=effective_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
            )
            title, text, warnings = self._sanitize_capture(capture)
            fenced = fence_untrusted_web_content(
                text[:2000],
                source_url=final_url,
                label="FORM_WORKFLOW_RESULT",
            )
            self._store.touch_last_used(profile.profile_name)
            return FormWorkflowResult(
                profile_name=profile.profile_name,
                url=normalized_url,
                final_url=final_url,
                dry_run=False,
                submitted=bool(submit_selector),
                fields_planned=len(fields),
                fields_filled=len(fields),
                field_previews=previews,
                page_title=title,
                fenced_snapshot=fenced,
                injection_warnings=warnings,
            )
        finally:
            await driver.close()

    async def track_shipment_or_flight(
        self,
        profile_name: str,
        *,
        kind: Literal["package", "flight"],
        tracking_id: str,
        url: str,
        status_selector: str | None = None,
        eta_selector: str | None = None,
        location_selector: str | None = None,
    ) -> TrackingStatusResult:
        """Check package or flight status via persistent profile and detect state changes."""
        cleaned_id = tracking_id.strip()
        if not cleaned_id:
            raise ValueError("tracking_id must be a non-empty string.")
        profile = self._store.require_approved_profile(profile_name)
        normalized_url, effective_domains = self._validate_profile_url(url, profile)

        selectors = [s for s in (status_selector, eta_selector, location_selector) if s]
        driver: PersistentBrowserDriver = self._driver_factory()
        try:
            await driver.open_profile(
                Path(profile.profile_dir),
                allowed_domains=effective_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
            )
            capture = await driver.visit_and_capture(normalized_url, selectors=selectors)
            final_url = validate_and_normalize_url(
                capture.final_url,
                allowed_domains=effective_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
            )
            _title, clean_text, warnings = self._sanitize_capture(capture)
        finally:
            await driver.close()

        status_source = (
            capture.selector_values.get(status_selector, "") if status_selector else ""
        ) or clean_text
        detected_status = _classify_tracking_status(status_source, kind)

        eta_text = ""
        if eta_selector and capture.selector_values.get(eta_selector):
            eta_text, _ = sanitize_untrusted_text(
                capture.selector_values[eta_selector], max_chars=120
            )
        else:
            eta_match = _ETA_RE.search(clean_text)
            if eta_match:
                eta_text = eta_match.group(1).strip(" .;")

        location_text = ""
        if location_selector and capture.selector_values.get(location_selector):
            location_text, _ = sanitize_untrusted_text(
                capture.selector_values[location_selector], max_chars=120
            )

        state = self._store.load_workflow_state(profile.profile_name)
        tracking_map = state.setdefault("tracking", {})
        track_key = f"{kind}:{cleaned_id}"
        previous_entry = tracking_map.get(track_key)
        previous_status = (
            str(previous_entry.get("status"))
            if isinstance(previous_entry, dict) and previous_entry.get("status")
            else None
        )
        status_changed = previous_status is not None and previous_status != detected_status

        now = datetime.now(UTC)
        tracking_map[track_key] = {
            "status": detected_status,
            "eta_text": eta_text,
            "location_text": location_text,
            "checked_at": now.isoformat(),
            "digest": compute_content_digest(clean_text or final_url)[:16],
        }
        self._store.save_workflow_state(profile.profile_name, state)
        self._store.touch_last_used(profile.profile_name)

        change_note = f" (changed from {previous_status})" if status_changed else ""
        summary = f"{kind.title()} {cleaned_id}: {detected_status}{change_note}"
        if eta_text:
            summary += f" | ETA: {eta_text}"
        if location_text:
            summary += f" | Location: {location_text}"

        fenced = fence_untrusted_web_content(
            clean_text[:800],
            source_url=final_url,
            label="TRACKING_SNAPSHOT",
        )
        return TrackingStatusResult(
            profile_name=profile.profile_name,
            kind=kind,
            tracking_id=cleaned_id,
            url=normalized_url,
            final_url=final_url,
            status=detected_status,
            previous_status=previous_status,
            status_changed=status_changed,
            eta_text=eta_text,
            location_text=location_text,
            summary=summary,
            fenced_excerpt=fenced,
            checked_at=now,
            injection_warnings=warnings,
        )

    async def check_price_drop(
        self,
        profile_name: str,
        *,
        item_id: str,
        item_name: str,
        url: str,
        price_selector: str | None = None,
        target_price: float | None = None,
        currency: str | None = None,
    ) -> PriceCheckResult:
        """Check product pricing inside a persistent profile and evaluate drops vs history."""
        cleaned_id = item_id.strip()
        if not cleaned_id:
            raise ValueError("item_id must be a non-empty string.")
        if target_price is not None and target_price < 0.0:
            raise ValueError("target_price must be non-negative.")

        profile = self._store.require_approved_profile(profile_name)
        normalized_url, effective_domains = self._validate_profile_url(url, profile)
        selectors = [price_selector] if price_selector else []

        driver: PersistentBrowserDriver = self._driver_factory()
        try:
            await driver.open_profile(
                Path(profile.profile_dir),
                allowed_domains=effective_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
            )
            capture = await driver.visit_and_capture(normalized_url, selectors=selectors)
            final_url = validate_and_normalize_url(
                capture.final_url,
                allowed_domains=effective_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
            )
            _title, clean_text, _warnings = self._sanitize_capture(capture)
        finally:
            await driver.close()

        price_source = (
            capture.selector_values.get(price_selector, "") if price_selector else ""
        ) or clean_text
        current_price, resolved_currency = _extract_price(price_source, currency)

        state = self._store.load_workflow_state(profile.profile_name)
        prices_map = state.setdefault("prices", {})
        prev = prices_map.get(cleaned_id)
        previous_price: float | None = None
        lowest_price = current_price
        if isinstance(prev, dict) and isinstance(prev.get("last_price"), (int, float)):
            previous_price = float(prev["last_price"])
            prev_low = prev.get("lowest_price")
            if isinstance(prev_low, (int, float)):
                lowest_price = min(float(prev_low), current_price)

        delta: float | None = None
        delta_percent: float | None = None
        price_dropped = False
        if previous_price is not None:
            delta = round(current_price - previous_price, 2)
            if previous_price > 0.0:
                delta_percent = round((delta / previous_price) * 100.0, 2)
            price_dropped = current_price < previous_price

        target_met = target_price is not None and current_price <= target_price
        now = datetime.now(UTC)
        prices_map[cleaned_id] = {
            "item_name": item_name.strip() or cleaned_id,
            "currency": resolved_currency,
            "last_price": current_price,
            "lowest_price": lowest_price,
            "checked_at": now.isoformat(),
        }
        self._store.save_workflow_state(profile.profile_name, state)
        self._store.touch_last_used(profile.profile_name)

        fenced = fence_untrusted_web_content(
            price_source[:400],
            source_url=final_url,
            label="PRICE_SNAPSHOT",
        )
        return PriceCheckResult(
            profile_name=profile.profile_name,
            item_id=cleaned_id,
            item_name=item_name.strip() or cleaned_id,
            url=normalized_url,
            final_url=final_url,
            currency=resolved_currency,
            current_price=current_price,
            previous_price=previous_price,
            lowest_price=lowest_price,
            target_price=target_price,
            delta=delta,
            delta_percent=delta_percent,
            price_dropped=price_dropped,
            target_met=target_met,
            checked_at=now,
            fenced_excerpt=fenced,
        )

    async def export_dashboard(
        self,
        profile_name: str,
        *,
        url: str,
        output_path: str | Path,
        export_format: Literal["csv", "json", "markdown", "screenshot", "pdf"] = "csv",
        table_selector: str | None = None,
        wait_selector: str | None = None,
        allowed_roots: Sequence[str | Path] | None = None,
    ) -> DashboardExportResult:
        """Export an authenticated web dashboard table or visual snapshot inside approved roots."""
        if not self._config.allow_file_transfer:
            raise BrowserSecurityError(
                "Dashboard export is disabled by policy (allow_file_transfer=False)."
            )
        profile = self._store.require_approved_profile(profile_name)
        normalized_url, effective_domains = self._validate_profile_url(url, profile)

        roots = allowed_roots if allowed_roots is not None else self._allowed_export_roots
        destination = _validate_export_destination(output_path, allowed_roots=roots)

        driver: PersistentBrowserDriver = self._driver_factory()
        row_count = 0
        col_count = 0
        try:
            await driver.open_profile(
                Path(profile.profile_dir),
                allowed_domains=effective_domains,
                blocked_domains=self._config.blocked_domains,
                allow_http=self._config.allow_http,
            )
            if export_format in {"screenshot", "pdf"}:
                raw_final = await driver.capture_binary_export(
                    normalized_url,
                    export_format=export_format,
                    destination=destination,
                    wait_selector=wait_selector,
                )
                final_url = validate_and_normalize_url(
                    raw_final,
                    allowed_domains=effective_domains,
                    blocked_domains=self._config.blocked_domains,
                    allow_http=self._config.allow_http,
                )
            else:
                capture = await driver.visit_and_capture(
                    normalized_url,
                    wait_selector=wait_selector,
                )
                final_url = validate_and_normalize_url(
                    capture.final_url,
                    allowed_domains=effective_domains,
                    blocked_domains=self._config.blocked_domains,
                    allow_http=self._config.allow_http,
                )
                headers, rows = _extract_html_tables(
                    capture.html,
                    table_selector=table_selector,
                )
                row_count = len(rows)
                col_count = len(headers)

                if export_format == "csv":
                    buf = io.StringIO()
                    writer = csv.writer(buf)
                    if headers:
                        writer.writerow(headers)
                    writer.writerows(rows)
                    destination.write_text(buf.getvalue(), encoding="utf-8", newline="\n")
                elif export_format == "json":
                    records = [dict(zip(headers, r, strict=False)) for r in rows]
                    payload = {
                        "source_url": final_url,
                        "exported_at": datetime.now(UTC).isoformat(),
                        "columns": headers,
                        "rows": records,
                    }
                    destination.write_text(
                        json.dumps(payload, indent=2) + "\n",
                        encoding="utf-8",
                        newline="\n",
                    )
                else:
                    md_lines = [f"# Dashboard Export: {capture.title or final_url}", ""]
                    if headers:
                        md_lines.append("| " + " | ".join(headers) + " |")
                        md_lines.append("| " + " | ".join("---" for _ in headers) + " |")
                        for row in rows:
                            escaped = [cell.replace("|", "\\|") for cell in row]
                            md_lines.append("| " + " | ".join(escaped) + " |")
                    else:
                        _t, clean_text, _w = self._sanitize_capture(capture)
                        md_lines.append(clean_text[:4000])
                    destination.write_text(
                        "\n".join(md_lines) + "\n",
                        encoding="utf-8",
                        newline="\n",
                    )
        finally:
            await driver.close()

        self._store.touch_last_used(profile.profile_name)
        file_bytes = destination.read_bytes()
        return DashboardExportResult(
            profile_name=profile.profile_name,
            url=normalized_url,
            final_url=final_url,
            export_format=export_format,
            output_path=str(destination),
            size_bytes=len(file_bytes),
            sha256=hashlib.sha256(file_bytes).hexdigest(),
            row_count=row_count,
            column_count=col_count,
        )
