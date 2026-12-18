"""Unit tests for Section 6 Pillar 2: Authenticated persistent browser workflows."""

from __future__ import annotations

import csv
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import pytest

from aura.browser import (
    BrowserConfig,
    BrowserSecurityError,
    CapturedPageData,
    FormFieldSpec,
    PersistentBrowserWorkflowEngine,
    PersistentProfileStore,
)


class _FakePersistentDriver:
    """Deterministic in-memory driver simulating an isolated persistent Playwright profile."""

    def __init__(self, responses: dict[str, list[CapturedPageData]]) -> None:
        self._responses = {url: list(items) for url, items in responses.items()}
        self.opened_dirs: list[Path] = []
        self.closed_count = 0
        self.filled_calls: list[tuple[str, list[FormFieldSpec], str | None]] = []

    async def open_profile(
        self,
        profile_dir: Path,
        *,
        allowed_domains: frozenset[str],
        blocked_domains: frozenset[str],
        allow_http: bool,
    ) -> None:
        self.opened_dirs.append(profile_dir)

    async def close(self) -> None:
        self.closed_count += 1

    def _next_page(self, url: str) -> CapturedPageData:
        queue = self._responses[url]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    async def visit_and_capture(
        self,
        url: str,
        *,
        selectors: Sequence[str] = (),
        wait_selector: str | None = None,
    ) -> CapturedPageData:
        return self._next_page(url)

    async def fill_and_submit(
        self,
        url: str,
        fields: Sequence[FormFieldSpec],
        *,
        submit_selector: str | None = None,
    ) -> CapturedPageData:
        self.filled_calls.append((url, list(fields), submit_selector))
        return self._next_page(url)

    async def capture_binary_export(
        self,
        url: str,
        *,
        export_format: Literal["screenshot", "pdf"],
        destination: Path,
        wait_selector: str | None = None,
    ) -> str:
        payload = b"%PDF-1.4 mock-dashboard" if export_format == "pdf" else b"\x89PNGmock-shot"
        destination.write_bytes(payload)
        return url


def test_persistent_profile_store_isolation_approval_and_validation(tmp_path: Path) -> None:
    store = PersistentProfileStore(tmp_path / "profiles")

    # Reject path traversal and malformed profile names
    for bad in ("", "../escape", "a/b", ".hidden", "profile with spaces"):
        with pytest.raises(BrowserSecurityError):
            store.create_profile(bad)

    # Unapproved by default -> fail closed
    rec = store.create_profile(
        "shopping_profile",
        approved_domains=["shop.example.com"],
        description="Isolated shopping session",
    )
    assert rec.approved is False
    assert Path(rec.profile_dir).resolve().is_relative_to(store.profiles_root)
    with pytest.raises(BrowserSecurityError, match="not user-approved"):
        store.require_approved_profile("shopping_profile")

    # Approve -> passes containment and approval gate
    approved = store.approve_profile("shopping_profile")
    assert approved.approved is True
    assert approved.approved_at is not None
    assert store.require_approved_profile("shopping_profile").profile_name == "shopping_profile"

    # Revoke -> fails closed again; delete removes directory
    revoked = store.revoke_profile("shopping_profile")
    assert revoked.approved is False
    with pytest.raises(BrowserSecurityError, match="not user-approved"):
        store.require_approved_profile("shopping_profile")

    assert store.delete_profile("shopping_profile") is True
    assert store.get_profile("shopping_profile") is None


@pytest.mark.asyncio
async def test_form_workflow_blocks_sensitive_fields_enforces_policy_and_submits(
    tmp_path: Path,
) -> None:
    store = PersistentProfileStore(tmp_path / "profiles")
    store.create_profile("work_forms", approved_domains=["forms.example.com"], approved=True)

    form_url = "https://forms.example.com/expense"
    driver = _FakePersistentDriver(
        {
            form_url: [
                CapturedPageData(
                    url=form_url,
                    final_url=form_url,
                    title="Expense Submitted",
                    html=(
                        "<html><title>Expense Submitted</title><body><p>Saved #42</p></body></html>"
                    ),
                )
            ]
        }
    )

    # 1. Policy allow_form_submission=False blocks live submission but permits dry_run
    strict_cfg = BrowserConfig(
        allowed_domains=frozenset({"forms.example.com"}),
        allow_form_submission=False,
    )
    strict_engine = PersistentBrowserWorkflowEngine(
        strict_cfg,
        store,
        driver_factory=lambda: driver,
    )
    fields = [
        FormFieldSpec(selector="#project", value="AURA-S6", field_name="project"),
        FormFieldSpec(
            selector="#notes",
            value="Internal code 99",
            field_name="notes",
            redact_in_preview=True,
        ),
    ]

    preview = await strict_engine.run_form_workflow(
        "work_forms",
        form_url,
        fields,
        submit_selector="#submit",
        dry_run=True,
    )
    assert preview.dry_run is True
    assert preview.submitted is False
    assert preview.fields_planned == 2
    assert preview.field_previews["notes"] == "[REDACTED]"
    assert driver.filled_calls == []

    with pytest.raises(BrowserSecurityError, match="allow_form_submission=False"):
        await strict_engine.run_form_workflow(
            "work_forms",
            form_url,
            fields,
            submit_selector="#submit",
            dry_run=False,
        )

    # 2. Sensitive credential/OTP/card fields are always blocked
    with pytest.raises(BrowserSecurityError, match="Sensitive form field"):
        await strict_engine.run_form_workflow(
            "work_forms",
            form_url,
            [FormFieldSpec(selector='input[type="password"]', value="secret123")],
            dry_run=True,
        )

    # 3. With allow_form_submission=True, live submission succeeds inside isolated profile
    open_cfg = BrowserConfig(
        allowed_domains=frozenset({"forms.example.com"}),
        allow_form_submission=True,
    )
    open_engine = PersistentBrowserWorkflowEngine(
        open_cfg,
        store,
        driver_factory=lambda: driver,
    )
    res = await open_engine.run_form_workflow(
        "work_forms",
        form_url,
        fields,
        submit_selector="#submit",
        dry_run=False,
    )
    assert res.submitted is True
    assert res.fields_filled == 2
    assert res.page_title == "Expense Submitted"
    assert "<UNTRUSTED_WEB_DATA" in res.fenced_snapshot
    assert len(driver.filled_calls) == 1
    assert driver.closed_count == 1


@pytest.mark.asyncio
async def test_package_flight_tracking_and_price_drop_monitoring_persist_history(
    tmp_path: Path,
) -> None:
    store = PersistentProfileStore(tmp_path / "profiles")
    store.create_profile(
        "personal_tracker",
        approved_domains=["track.example.com", "shop.example.com"],
        approved=True,
    )
    config = BrowserConfig(
        allowed_domains=frozenset({"track.example.com", "shop.example.com"}),
    )

    pkg_url = "https://track.example.com/pkg/ZX99"
    flight_url = "https://track.example.com/flight/AI101"
    shop_url = "https://shop.example.com/item/laptop-stand"

    driver = _FakePersistentDriver(
        {
            pkg_url: [
                CapturedPageData(
                    url=pkg_url,
                    final_url=pkg_url,
                    html="<html><body><p>Package is In Transit. ETA: Dec 18</p></body></html>",
                    selector_values={".status": "In Transit", ".loc": "Delhi Hub"},
                ),
                CapturedPageData(
                    url=pkg_url,
                    final_url=pkg_url,
                    html="<html><body><p>Delivered to reception desk.</p></body></html>",
                    selector_values={".status": "Delivered", ".loc": "Greater Noida"},
                ),
            ],
            flight_url: [
                CapturedPageData(
                    url=flight_url,
                    final_url=flight_url,
                    html=(
                        "<html><body><p>Flight AI101 Delayed. Expected: 19:45 IST</p></body></html>"
                    ),
                )
            ],
            shop_url: [
                CapturedPageData(
                    url=shop_url,
                    final_url=shop_url,
                    html="<html><body><span class='price'>₹2,499.00</span></body></html>",
                    selector_values={".price": "₹2,499.00"},
                ),
                CapturedPageData(
                    url=shop_url,
                    final_url=shop_url,
                    html="<html><body><span class='price'>₹1,999.00</span></body></html>",
                    selector_values={".price": "₹1,999.00"},
                ),
            ],
        }
    )

    engine = PersistentBrowserWorkflowEngine(config, store, driver_factory=lambda: driver)

    # Package tracking transition: in_transit -> delivered
    first_pkg = await engine.track_shipment_or_flight(
        "personal_tracker",
        kind="package",
        tracking_id="ZX99",
        url=pkg_url,
        status_selector=".status",
        location_selector=".loc",
    )
    assert first_pkg.status == "in_transit"
    assert first_pkg.status_changed is False
    assert first_pkg.location_text == "Delhi Hub"

    second_pkg = await engine.track_shipment_or_flight(
        "personal_tracker",
        kind="package",
        tracking_id="ZX99",
        url=pkg_url,
        status_selector=".status",
        location_selector=".loc",
    )
    assert second_pkg.status == "delivered"
    assert second_pkg.previous_status == "in_transit"
    assert second_pkg.status_changed is True

    # Flight tracking
    flight = await engine.track_shipment_or_flight(
        "personal_tracker",
        kind="flight",
        tracking_id="AI101",
        url=flight_url,
    )
    assert flight.status == "delayed"
    assert "19:45" in flight.eta_text

    # Price drop monitoring: ₹2,499 -> ₹1,999 (below ₹2,100 target)
    p1 = await engine.check_price_drop(
        "personal_tracker",
        item_id="stand-1",
        item_name="Aluminum Stand",
        url=shop_url,
        price_selector=".price",
        target_price=2100.0,
    )
    assert p1.currency == "INR"
    assert p1.current_price == pytest.approx(2499.0)
    assert p1.price_dropped is False
    assert p1.target_met is False

    p2 = await engine.check_price_drop(
        "personal_tracker",
        item_id="stand-1",
        item_name="Aluminum Stand",
        url=shop_url,
        price_selector=".price",
        target_price=2100.0,
    )
    assert p2.previous_price == pytest.approx(2499.0)
    assert p2.current_price == pytest.approx(1999.0)
    assert p2.lowest_price == pytest.approx(1999.0)
    assert p2.delta == pytest.approx(-500.0)
    assert p2.price_dropped is True
    assert p2.target_met is True


@pytest.mark.asyncio
async def test_dashboard_export_csv_json_markdown_pdf_and_security_boundaries(
    tmp_path: Path,
) -> None:
    export_dir = tmp_path / "exports"
    export_dir.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()

    store = PersistentProfileStore(tmp_path / "profiles")
    store.create_profile("analytics", approved_domains=["dash.example.com"], approved=True)

    dash_url = "https://dash.example.com/metrics"
    dash_html = (
        "<html><head><title>Weekly KPIs</title></head><body>"
        "<table id='kpi'><tr><th>Metric</th><th>Value</th></tr>"
        "<tr><td>Latency</td><td>42 ms</td></tr>"
        "<tr><td>Uptime</td><td>99.98%</td></tr></table>"
        "</body></html>"
    )
    driver = _FakePersistentDriver(
        {
            dash_url: [
                CapturedPageData(
                    url=dash_url,
                    final_url=dash_url,
                    title="Weekly KPIs",
                    html=dash_html,
                )
            ]
        }
    )

    # 1. Fail closed when allow_file_transfer=False
    blocked_cfg = BrowserConfig(
        allowed_domains=frozenset({"dash.example.com"}),
        allow_file_transfer=False,
    )
    blocked_engine = PersistentBrowserWorkflowEngine(
        blocked_cfg,
        store,
        allowed_export_roots=[export_dir],
        driver_factory=lambda: driver,
    )
    with pytest.raises(BrowserSecurityError, match="allow_file_transfer=False"):
        await blocked_engine.export_dashboard(
            "analytics",
            url=dash_url,
            output_path=export_dir / "kpi.csv",
            export_format="csv",
        )

    # 2. Export CSV, JSON, Markdown, and PDF inside approved export_dir
    open_cfg = BrowserConfig(
        allowed_domains=frozenset({"dash.example.com"}),
        allow_file_transfer=True,
    )
    engine = PersistentBrowserWorkflowEngine(
        open_cfg,
        store,
        allowed_export_roots=[export_dir],
        driver_factory=lambda: driver,
    )

    csv_res = await engine.export_dashboard(
        "analytics",
        url=dash_url,
        output_path=export_dir / "kpi.csv",
        export_format="csv",
        table_selector="#kpi",
    )
    assert csv_res.row_count == 2
    assert csv_res.column_count == 2
    with (export_dir / "kpi.csv").open(encoding="utf-8") as handle:
        rows = list(csv.reader(handle))
    assert rows == [["Metric", "Value"], ["Latency", "42 ms"], ["Uptime", "99.98%"]]

    json_res = await engine.export_dashboard(
        "analytics",
        url=dash_url,
        output_path=export_dir / "kpi.json",
        export_format="json",
        table_selector="#kpi",
    )
    parsed_json = json.loads((export_dir / "kpi.json").read_text(encoding="utf-8"))
    assert json_res.row_count == 2
    assert parsed_json["rows"][0] == {"Metric": "Latency", "Value": "42 ms"}

    md_res = await engine.export_dashboard(
        "analytics",
        url=dash_url,
        output_path=export_dir / "kpi.md",
        export_format="markdown",
        table_selector="#kpi",
    )
    assert md_res.row_count == 2
    assert "| Latency | 42 ms |" in (export_dir / "kpi.md").read_text(encoding="utf-8")

    pdf_res = await engine.export_dashboard(
        "analytics",
        url=dash_url,
        output_path=export_dir / "kpi.pdf",
        export_format="pdf",
    )
    assert pdf_res.size_bytes > 0
    assert (export_dir / "kpi.pdf").read_bytes().startswith(b"%PDF-1.4")

    # 3. Path traversal outside export_dir fails closed
    with pytest.raises(BrowserSecurityError, match="outside configured approved directories"):
        await engine.export_dashboard(
            "analytics",
            url=dash_url,
            output_path=outside_dir / "escape.csv",
            export_format="csv",
        )

    # 4. Domain outside profile approved_domains fails closed even if globally allowed
    broader_cfg = BrowserConfig(
        allowed_domains=frozenset({"dash.example.com", "other.example.com"}),
        allow_file_transfer=True,
    )
    broader_engine = PersistentBrowserWorkflowEngine(
        broader_cfg,
        store,
        allowed_export_roots=[export_dir],
        driver_factory=lambda: driver,
    )
    with pytest.raises(BrowserSecurityError):
        await broader_engine.export_dashboard(
            "analytics",
            url="https://other.example.com/secret",
            output_path=export_dir / "bad.csv",
            export_format="csv",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_at", ["launch", "route"])
async def test_open_profile_cancelled_error_closes_partial_resources(
    tmp_path, monkeypatch, cancel_at: str
) -> None:
    import asyncio
    import sys
    from types import ModuleType

    from aura.browser.persistent_workflows import PlaywrightPersistentDriver
    from aura.core.config import Settings

    events: list[str] = []

    class _FakeContext:
        async def route(self, _pattern, _handler) -> None:
            if cancel_at == "route":
                raise asyncio.CancelledError("cancelled during route")

        async def close(self) -> None:
            events.append("ctx.close")

    fake_ctx = _FakeContext()

    class _FakeChromium:
        async def launch_persistent_context(self, **_kwargs) -> _FakeContext:
            if cancel_at == "launch":
                raise asyncio.CancelledError("cancelled during launch")
            return fake_ctx

    class _FakePlaywright:
        def __init__(self) -> None:
            self.chromium = _FakeChromium()

        async def stop(self) -> None:
            events.append("pw.stop")

    fake_pw = _FakePlaywright()

    class _FakeStarter:
        async def start(self) -> _FakePlaywright:
            return fake_pw

    fake_mod = ModuleType("playwright.async_api")
    fake_mod.async_playwright = _FakeStarter
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_mod)

    driver = PlaywrightPersistentDriver(Settings(_env_file=None).to_browser_config())
    with pytest.raises(asyncio.CancelledError):
        await driver.open_profile(
            tmp_path / "profile",
            allowed_domains=frozenset({"example.com"}),
            blocked_domains=frozenset(),
            allow_http=False,
        )

    expected = ["pw.stop"] if cancel_at == "launch" else ["ctx.close", "pw.stop"]
    assert events == expected
    assert driver._playwright is None
    assert driver._context is None
