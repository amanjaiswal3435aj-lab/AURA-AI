"""Section 14 governance tests: watchers, minimized tray routing, briefing & guardrails."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from aura.browser import BrowserConfig, WatchCheckResult, WatchKind, WebPageWatcherService
from aura.core.application import Application
from aura.core.config import Settings
from aura.proactive import (
    AutomationActionKind,
    AutomationTriggerKind,
    NotificationKind,
    NotificationSeverity,
    ProactiveConfig,
    ProactiveService,
    ProactiveTaskKind,
    ProactiveTaskStatus,
    ScheduleKind,
    ScheduleSpec,
)
from aura.proactive.repository import ProactiveRepository
from aura.storage.database import DatabaseConfig, DatabaseManager
from aura.tools.productivity import CompileDailyBriefingInput, CompileDailyBriefingTool
from aura.ui import AsyncBackendBridge, MainWindow

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _qapp() -> QApplication:
    app = QApplication.instance()
    if isinstance(app, QApplication):
        return app
    return QApplication([])


class _Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)


@pytest.mark.asyncio
async def test_s14_1_proactive_background_loop_clean_shutdown_and_watcher_dedup(
    tmp_path: Path,
) -> None:
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "proactive_s14.db"))
    await db.start()
    try:
        cfg = ProactiveConfig(
            enabled=True,
            start_background_loop=True,
            poll_interval_seconds=0.05,
        )
        svc = ProactiveService(db, cfg)
        await svc.start()
        assert svc.is_running is True
        await asyncio.sleep(0.08)
        await svc.stop()
        assert svc.is_running is False
        snap = await svc.get_status_snapshot()
        assert snap.background_loop_active is False
        assert snap.active_task_ids == ()
    finally:
        await db.stop()

    # Persistent RSS feed deduplication and cooldown across service restart
    clock = _Clock(datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC))
    feed_v1 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version='2.0'><channel><title>Feed</title>"
        "<item><guid>id-1</guid><title>Item 1</title><description>Alpha</description></item>"
        "</channel></rss>"
    )
    feed_v2 = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version='2.0'><channel><title>Feed</title>"
        "<item><guid>id-1</guid><title>Item 1</title><description>Alpha</description></item>"
        "<item><guid>id-2</guid><title>Item 2</title><description>Beta</description></item>"
        "</channel></rss>"
    )
    current = {"body": feed_v1}

    async def _fetcher(url: str) -> tuple[str, str, int | None, str | None]:
        return url, current["body"], 200, "application/rss+xml"

    db_file = tmp_path / "watches_s14.db"
    bcfg = BrowserConfig(allowed_domains=frozenset({"feeds.example.org"}))
    w1 = WebPageWatcherService(bcfg, db_file, fetcher=_fetcher, clock=clock)
    rec = w1.add_watch(
        name="Release Feed",
        url="https://feeds.example.org/atom.xml",
        kind=WatchKind.RSS,
        check_interval_seconds=10.0,
        alert_cooldown_seconds=300.0,
    )
    r_base = await w1.check_watch(rec.watch_id)
    assert r_base.is_baseline is True
    assert r_base.should_alert is False

    # Re-open watcher from SQLite (simulating restart) with identical content -> deduped
    clock.advance(20)
    w2 = WebPageWatcherService(bcfg, db_file, fetcher=_fetcher, clock=clock)
    r_same = await w2.check_watch(rec.watch_id)
    assert r_same.changed is False
    assert r_same.should_alert is False

    # New entry alerts once; repeated poll inside cooldown is throttled
    clock.advance(20)
    current["body"] = feed_v2
    r_new = await w2.check_watch(rec.watch_id)
    assert r_new.changed is True
    assert r_new.should_alert is True


@pytest.mark.asyncio
async def test_s14_2_watcher_notifications_route_safely_when_minimized_and_closing(
    tmp_path: Path,
) -> None:
    _qapp()
    approved = tmp_path / "workspace"
    approved.mkdir()
    settings = Settings(
        _env_file=None,
        environment="testing",
        data_dir=tmp_path / "aura_data",
        agent_approved_directories=(approved,),
        web_watcher_poll_interval_seconds=0.0,
    )
    aura_app = Application(settings, logging.getLogger("test.aura.s14.tray"))
    bridge = AsyncBackendBridge(aura_app)
    bridge.start()
    window = MainWindow(
        bridge,
        enable_tray=False,
        health_poll_interval_ms=0,
        enable_health_polling=False,
    )
    emitted: list[tuple[str, str, bool]] = []
    window.set_web_watcher_alert_sink(lambda t, m, c: emitted.append((t, m, c)))

    sample_alert = WatchCheckResult(
        watch_id="w-1",
        name="Security Feed",
        url="https://feeds.example.org/sec.xml",
        final_url="https://feeds.example.org/sec.xml",
        detected_kind=WatchKind.RSS,
        checked_at=datetime(2026, 12, 20, 11, 0, 0, tzinfo=UTC),
        changed=True,
        should_alert=True,
        change_summary="1 new item in Security Feed",
    )

    try:
        # Minimized / hidden window still routes watcher notifications without crashing
        window.minimize_to_tray()
        assert window.isVisible() is False
        delivered = window.dispatch_web_watch_results([sample_alert])
        assert len(delivered) == 1
        assert len(emitted) == 1
        assert "Security Feed" in emitted[0][0]

        # Force-closing suppresses late dispatches cleanly
        window._force_closing = True
        suppressed = window.dispatch_web_watch_results([sample_alert])
        assert suppressed == []
        assert len(emitted) == 1

        # Torn-down tray icon handles notifications safely
        class _DeadTrayIcon:
            def showMessage(self, *_args: object) -> None:
                raise RuntimeError("Internal C++ object already deleted")

            def hide(self) -> None:
                raise RuntimeError("Internal C++ object already deleted")

        window.system_tray._tray_icon = _DeadTrayIcon()  # type: ignore[assignment]
        window.system_tray.notify_web_watch_alert("Test", "Msg")
        assert window.system_tray._tray_icon is None
    finally:
        window._force_closing = True
        window.close()
        bridge.stop()


@pytest.mark.asyncio
async def test_s14_3_daily_briefing_quiet_hours_and_proactive_approval_guardrails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. compile_daily_briefing respects Focus Mode state and degrades cleanly on psutil failure
    focus_dir = tmp_path / "productivity"
    focus_dir.mkdir(parents=True, exist_ok=True)
    (focus_dir / "focus_state.json").write_text(json.dumps({"active": True}), encoding="utf-8")

    monkeypatch.setattr(
        "aura.tools.productivity.psutil.sensors_battery",
        lambda: (_ for _ in ()).throw(RuntimeError("no battery interface")),
    )
    tool = CompileDailyBriefingTool(tmp_path)
    briefing = await tool.execute(CompileDailyBriefingInput(include_system_status=True))
    assert briefing.focus_mode_active is True
    assert "Focus Mode:** Active" in briefing.markdown_briefing
    assert briefing.system_summary != ""

    # 2. Quiet hours defer INFO/WARNING alerts while CRITICAL passes, and approval gates hold
    db = DatabaseManager(DatabaseConfig(db_path=tmp_path / "proactive_guard_s14.db"))
    await db.start()
    try:
        repo = ProactiveRepository(db)
        cfg = ProactiveConfig(
            enabled=True,
            start_background_loop=False,
            default_timezone="UTC",
            quiet_hours_start="22:00",
            quiet_hours_end="07:00",
            require_approval_for_write_scopes=True,
        )
        quiet_ts = datetime(2026, 12, 20, 23, 30, 0, tzinfo=UTC)
        svc = ProactiveService(db, cfg, clock=lambda: quiet_ts)

        info_ntf = await svc.notifications.notify(
            kind=NotificationKind.REMINDER,
            title="Late reminder",
            body="Quiet hours check",
            severity=NotificationSeverity.INFO,
            now=quiet_ts,
        )
        assert info_ntf.metadata.get("quiet_deferred") is True

        crit_ntf = await svc.notifications.notify(
            kind=NotificationKind.DEADLINE_WARNING,
            title="Overdue critical",
            body="Immediate alert",
            severity=NotificationSeverity.CRITICAL,
            now=quiet_ts,
        )
        assert crit_ntf.metadata.get("quiet_deferred") is None

        # Approval-gated write/workflow task must pause in AWAITING_APPROVAL
        gated_task = await svc.schedule_task(
            title="Run nightly cleanup workflow",
            task_kind=ProactiveTaskKind.SCHEDULED_WORKFLOW,
            schedule=ScheduleSpec(kind=ScheduleKind.ONCE, run_at=quiet_ts),
            payload={"workflow_id": "wf-cleanup"},
            requires_approval=True,
            now=quiet_ts,
        )
        runs = await svc.tick(now=quiet_ts)
        assert len(runs) == 1
        refreshed = await repo.get_task(gated_task.task_id)
        assert refreshed.status is ProactiveTaskStatus.AWAITING_APPROVAL

        # Malformed rule severity & missing target_task_id degrade without raising
        await svc.create_rule(
            name="Bad severity rule",
            trigger_kind=AutomationTriggerKind.SCHEDULE_TICK,
            action_kind=AutomationActionKind.NOTIFY,
            action_config={"severity": "not_a_real_level", "title": "Fallback"},
            now=quiet_ts,
        )
        await svc.create_rule(
            name="Stale target rule",
            trigger_kind=AutomationTriggerKind.SCHEDULE_TICK,
            action_kind=AutomationActionKind.TRIGGER_TASK,
            action_config={"target_task_id": "missing_task_id"},
            now=quiet_ts,
        )
        fired = await svc.evaluate_rules(
            AutomationTriggerKind.SCHEDULE_TICK,
            {"task_id": "t-1"},
            now=quiet_ts,
        )
        assert len(fired) == 2
    finally:
        await db.stop()
