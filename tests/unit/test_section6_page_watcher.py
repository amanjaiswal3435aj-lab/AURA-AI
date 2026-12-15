"""Unit tests for Section 6 Pillar 3: Web Page & RSS Watcher service."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from aura.browser import (
    BrowserConfig,
    BrowserSecurityError,
    WatchKind,
    WebPageWatcherService,
)


class _MutableClock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@pytest.mark.asyncio
async def test_webpage_watcher_strips_noise_summarizes_only_diffs_and_persists_sqlite(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "web_watchers.db"
    clock = _MutableClock(datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC))
    config = BrowserConfig(allowed_domains=frozenset({"status.example.org"}))

    url = "https://status.example.org/releases"
    pages = [
        (
            "<html><head><title>Release Notes</title></head><body>"
            "<main id='notes'>"
            "<p>Updated 2 minutes ago</p>"
            "<p>AURA Core v1.0 stable build</p>"
            "<p>Memory index runs locally</p>"
            "<p>Copyright 2026 Example Org</p>"
            "</main></body></html>"
        ),
        # Second fetch changes ONLY volatile noise (timestamp, views, copyright)
        (
            "<html><head><title>Release Notes</title></head><body>"
            "<main id='notes'>"
            "<p>Updated 15 minutes ago</p>"
            "<p>2026-12-15T10:05:00Z</p>"
            "<p>1,420 views</p>"
            "<p>AURA Core v1.0 stable build</p>"
            "<p>Memory index runs locally</p>"
            "<p>Copyright 2026 Example Org</p>"
            "</main></body></html>"
        ),
        # Third fetch makes a real release update
        (
            "<html><head><title>Release Notes</title></head><body>"
            "<main id='notes'>"
            "<p>AURA Core v1.1 adds Web Page Watcher</p>"
            "<p>Memory index runs locally</p>"
            "<p>Supports RSS and Atom change summaries</p>"
            "</main></body></html>"
        ),
    ]
    call_idx = 0

    async def _fetcher(target_url: str) -> tuple[str, str, int | None, str | None]:
        nonlocal call_idx
        html_body = pages[min(call_idx, len(pages) - 1)]
        call_idx += 1
        return target_url, html_body, 200, "text/html"

    svc = WebPageWatcherService(config, db_path, fetcher=_fetcher, clock=clock)
    watch = svc.add_watch(
        name="Release Notes",
        url=url,
        kind=WatchKind.WEBPAGE,
        selector="#notes",
        check_interval_seconds=60.0,
        alert_cooldown_seconds=300.0,
    )

    # 1. Baseline capture -> not flagged as a change or alert
    r1 = await svc.check_watch(watch.watch_id)
    assert r1.is_baseline is True
    assert r1.changed is False
    assert r1.should_alert is False
    assert r1.detected_kind is WatchKind.WEBPAGE

    # 2. Noise-only edit -> no substantive change detected
    clock.advance(65)
    r2 = await svc.check_watch(watch.watch_id)
    assert r2.is_baseline is False
    assert r2.changed is False
    assert r2.should_alert is False
    assert "No substantive changes" in r2.change_summary

    # 3. Real content edit -> summarizes ONLY changed lines (unchanged line omitted)
    clock.advance(65)
    r3 = await svc.check_watch(watch.watch_id)
    assert r3.changed is True
    assert r3.should_alert is True
    assert "AURA Core v1.1 adds Web Page Watcher" in r3.added_lines
    assert "Supports RSS and Atom change summaries" in r3.added_lines
    assert "AURA Core v1.0 stable build" in r3.removed_lines
    assert "Memory index runs locally" not in r3.change_summary
    assert "<UNTRUSTED_WEB_DATA" in r3.fenced_diff

    # 4. Restart service against same SQLite DB -> history and watch state persist
    restarted = WebPageWatcherService(config, db_path, fetcher=_fetcher, clock=clock)
    reloaded_watch = restarted.get_watch(watch.watch_id)
    assert reloaded_watch is not None
    assert reloaded_watch.last_digest == r3.content_digest
    history = restarted.get_snapshot_history(watch.watch_id, limit=5)
    assert len(history) == 2
    assert history[0].changed is True
    assert history[1].changed is False


@pytest.mark.asyncio
async def test_rss_and_atom_feed_watcher_detects_new_and_updated_entries_only(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "feeds.db"
    clock = _MutableClock(datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC))
    config = BrowserConfig(allowed_domains=frozenset({"feeds.example.org"}))

    rss_url = "https://feeds.example.org/changelog.xml"
    rss_v1 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version='2.0'><channel><title>AURA Feed</title>"
        "<item><guid>rel-1</guid><title>Release 1.0</title>"
        "<link>https://feeds.example.org/1</link>"
        "<description>Initial release details.</description></item>"
        "<item><guid>rel-2</guid><title>Release 1.1</title>"
        "<link>https://feeds.example.org/2</link>"
        "<description>Added voice pipeline.</description></item>"
        "</channel></rss>"
    )
    rss_v2 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version='2.0'><channel><title>AURA Feed</title>"
        "<item><guid>rel-1</guid><title>Release 1.0</title>"
        "<link>https://feeds.example.org/1</link>"
        "<description>Initial release details.</description></item>"
        "<item><guid>rel-2</guid><title>Release 1.1</title>"
        "<link>https://feeds.example.org/2</link>"
        "<description>Added voice pipeline and tray alerts.</description></item>"
        "<item><guid>rel-3</guid><title>Release 1.2</title>"
        "<link>https://feeds.example.org/3</link>"
        "<description>Web Page Watcher launched.</description></item>"
        "</channel></rss>"
    )
    payloads = [rss_v1, rss_v2]

    async def _fetcher(target_url: str) -> tuple[str, str, int | None, str | None]:
        body = payloads.pop(0) if len(payloads) > 1 else payloads[0]
        return target_url, body, 200, "application/rss+xml"

    svc = WebPageWatcherService(config, db_path, fetcher=_fetcher, clock=clock)
    watch = svc.add_watch(
        name="AURA Feed",
        url=rss_url,
        kind=WatchKind.AUTO,
        alert_cooldown_seconds=600.0,
    )

    base = await svc.check_watch(watch.watch_id)
    assert base.is_baseline is True
    assert base.detected_kind is WatchKind.RSS

    clock.advance(120)
    delta = await svc.check_watch(watch.watch_id)
    assert delta.changed is True
    assert delta.should_alert is True
    assert [it.item_id for it in delta.new_feed_items] == ["rel-3"]
    assert [it.item_id for it in delta.updated_feed_items] == ["rel-2"]
    assert delta.removed_feed_item_ids == ()
    assert "Release 1.2" in delta.change_summary
    assert "Release 1.1" in delta.change_summary
    assert "Release 1.0" not in delta.change_summary


@pytest.mark.asyncio
async def test_watcher_alert_cooldown_throttling_and_due_batch_checks(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cooldown.db"
    clock = _MutableClock(datetime(2026, 12, 15, 14, 0, 0, tzinfo=UTC))
    config = BrowserConfig(allowed_domains=frozenset({"alerts.example.org"}))

    url = "https://alerts.example.org/status"
    version = 0

    async def _fetcher(target_url: str) -> tuple[str, str, int | None, str | None]:
        nonlocal version
        version += 1
        return (
            target_url,
            f"<html><body><p>Status revision {version}</p></body></html>",
            200,
            "text/html",
        )

    svc = WebPageWatcherService(config, db_path, fetcher=_fetcher, clock=clock)
    watch = svc.add_watch(
        name="Status Board",
        url=url,
        check_interval_seconds=60.0,
        alert_cooldown_seconds=300.0,
    )

    # Baseline
    await svc.check_watch(watch.watch_id)

    # First change alerts immediately
    clock.advance(60)
    c1 = await svc.check_watch(watch.watch_id)
    assert c1.changed is True
    assert c1.should_alert is True
    assert c1.alert_suppressed_by_cooldown is False

    # Second change 100s later is throttled by 300s cooldown
    clock.advance(100)
    c2 = await svc.check_watch(watch.watch_id)
    assert c2.changed is True
    assert c2.should_alert is False
    assert c2.alert_suppressed_by_cooldown is True
    assert c2.cooldown_remaining_seconds == pytest.approx(200.0)

    # force_alert bypasses cooldown
    clock.advance(10)
    c3 = await svc.check_watch(watch.watch_id, force_alert=True)
    assert c3.changed is True
    assert c3.should_alert is True

    # Batch check_due_watches skips watch until interval elapses
    clock.advance(30)
    not_due = await svc.check_due_watches()
    assert not_due == ()

    # After 300s total since last alert (> 60s interval and >= 300s cooldown), due batch alerts
    clock.advance(300)
    due_results = await svc.check_due_watches()
    assert len(due_results) == 1
    assert due_results[0].changed is True
    assert due_results[0].should_alert is True

    # Pause & remove lifecycle
    paused = svc.set_watch_enabled(watch.watch_id, False)
    assert paused.enabled is False
    assert await svc.check_due_watches(force_all=True) == ()
    assert svc.remove_watch(watch.watch_id) is True
    assert svc.get_watch(watch.watch_id) is None


@pytest.mark.asyncio
async def test_watcher_enforces_domain_allowlist_and_blocks_ssrf_redirects(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "sec.db"
    config = BrowserConfig(allowed_domains=frozenset({"safe.example.org"}))
    svc = WebPageWatcherService(config, db_path)

    with pytest.raises(BrowserSecurityError):
        svc.add_watch(name="Disallowed", url="https://evil.example.net/feed.xml")

    def _redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:9000/internal"})

    transport = httpx.MockTransport(_redirect_handler)
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(BrowserSecurityError):
            await svc._http_fetch_validated("https://safe.example.org/feed", client=client)
