"""Unit tests for Slice 3.3: Temporal and Episodic Recall."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from aura.memory.episodic_recall import (
    EpisodicMemoryStore,
    EpisodicRecallEngine,
    resolve_temporal_expression,
)


def test_resolve_last_tuesday_relative_to_reference_date() -> None:
    # Monday Dec 14, 2026 -> previous Tuesday is Dec 8, 2026
    ref_now = datetime(2026, 12, 14, 23, 19, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    window = resolve_temporal_expression(
        "What did we decide about the database schema last Tuesday?",
        reference_now=ref_now,
    )
    assert window is not None
    assert window.target_date is not None
    assert window.target_date.date().isoformat() == "2026-12-08"

    tuesday_evening = datetime(2026, 12, 8, 18, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    other_day = datetime(2026, 12, 11, 14, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert window.contains(tuesday_evening) is True
    assert window.contains(other_day) is False


def test_recall_prioritizes_matching_topic_and_timestamp(tmp_path: Path) -> None:
    db_path = tmp_path / "episodes.sqlite"
    store = EpisodicMemoryStore(db_path)
    tz = timezone(timedelta(hours=5, minutes=30))
    ref_now = datetime(2026, 12, 14, 23, 19, tzinfo=tz)

    # Last Tuesday (Dec 8, 2026): schema decision
    store.add_episode(
        "Decided to use SQLite with WAL mode and SQLAlchemy checkpoints for the schema.",
        datetime(2026, 12, 8, 19, 15, tzinfo=tz),
        role="assistant",
        session_id="sess-dec-08",
        project_name="AURA AI",
        topics=["database", "schema", "sqlite"],
    )
    # Earlier topic mention on a different day
    store.add_episode(
        "Drafted initial database schema notes before testing migrations.",
        datetime(2026, 12, 2, 10, 0, tzinfo=tz),
        role="user",
        session_id="sess-dec-02",
        project_name="AURA AI",
        topics=["database", "schema"],
    )
    # Same Tuesday but unrelated topic
    store.add_episode(
        "Reviewed BGMI 60 FPS gyroscope sensitivity notes.",
        datetime(2026, 12, 8, 21, 0, tzinfo=tz),
        role="user",
        session_id="sess-dec-08",
        topics=["gaming"],
    )

    store.close()
    reopened = EpisodicMemoryStore(db_path)
    engine = EpisodicRecallEngine(reopened)

    hits = engine.recall(
        "What did we decide about the database schema last Tuesday?",
        top_k=2,
        reference_now=ref_now,
    )
    assert len(hits) >= 1
    top = hits[0]
    assert "WAL mode" in top.episode.content
    assert top.in_temporal_window is True
    assert top.episode.session_id == "sess-dec-08"
    reopened.close()
