"""Unit tests for Section 7 Smart Nudges and Follow-Up Tracker."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from aura.proactive.nudges import CommitmentStatus, FollowUpTracker, extract_commitments


def test_extract_commitment_and_surface_nudge_before_deadline() -> None:
    # Tuesday 2026-12-15 10:00 UTC -> Friday 2026-12-18 17:00 UTC
    now = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)
    items = extract_commitments(
        "Hey team, I'll send the report by Friday. Also grabbing coffee later.",
        now=now,
        source="chat",
    )
    assert len(items) == 1
    summary, due_at, src = items[0]
    assert "send the report" in summary
    assert src == "chat"
    assert due_at == datetime(2026, 12, 18, 17, 0, tzinfo=UTC)


def test_tracker_persists_nudges_respects_cooldown_snooze_and_completion(tmp_path: Path) -> None:
    current = datetime(2026, 12, 17, 18, 0, tzinfo=UTC)

    def _clock() -> datetime:
        return current

    tracker = FollowUpTracker(
        tmp_path / "nudges.db",
        clock=_clock,
        nudge_cooldown_seconds=3600.0,
    )
    created = tracker.ingest_text(
        "I'll send the report by tomorrow.",
        source="note",
    )
    assert len(created) == 1
    cmt_id = created[0].commitment_id

    # Due is 2026-12-18 10:00 UTC (16h away) -> outside 12h lead window
    assert tracker.collect_due_nudges(lead_window=timedelta(hours=12)) == []

    # Advance 6h to 2026-12-18 00:00 UTC (10h away) -> inside 12h lead window -> emits 1 nudge
    current = current + timedelta(hours=6)
    nudges_1 = tracker.collect_due_nudges(lead_window=timedelta(hours=12))
    assert len(nudges_1) == 1
    assert nudges_1[0].commitment_id == cmt_id
    assert nudges_1[0].overdue is False

    # Immediate re-check within 1h cooldown -> suppressed
    assert tracker.collect_due_nudges(lead_window=timedelta(hours=12)) == []

    # Snooze for 3 hours -> suppressed while snoozed
    snoozed = tracker.snooze_commitment(cmt_id, minutes=180)
    assert snoozed.status == CommitmentStatus.SNOOZED
    current = current + timedelta(hours=2)
    assert tracker.collect_due_nudges(lead_window=timedelta(hours=12)) == []

    # Complete commitment -> no further nudges even after cooldown
    current = current + timedelta(hours=3)
    tracker.complete_commitment(cmt_id)
    assert tracker.collect_due_nudges(lead_window=timedelta(hours=12)) == []


def test_follow_up_tracker_closes_sqlite_connections_without_resource_warning(
    tmp_path: Path,
) -> None:
    import gc
    import warnings
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        tracker = FollowUpTracker(tmp_path / "clean_nudges.db", clock=lambda: now)
        rec = tracker.add_commitment("Send report", now + timedelta(hours=1))
        tracker.collect_due_nudges(lead_window=timedelta(hours=2))
        tracker.complete_commitment(rec.commitment_id)
        del tracker
        gc.collect()

    resource_warnings = [w for w in caught if issubclass(w.category, ResourceWarning)]
    assert resource_warnings == []
