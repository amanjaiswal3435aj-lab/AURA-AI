"""Unit tests for persisting MeetingAssistant summaries and action items in AuraMemoryFacade."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from aura.memory.episodic_recall import EpisodicMemoryStore
from aura.memory.facade import AuraMemoryFacade
from aura.memory.personal_memory import MemoryCategory, MemoryScope, PersonalMemoryStore
from aura.multimodal.meeting_memory import MeetingMemoryBridge
from aura.multimodal.voice_vision import MeetingAssistant


def test_persist_meeting_redacts_stores_and_recalls_across_restart(tmp_path: Path) -> None:
    personal_db = tmp_path / "personal.db"
    episodic_db = tmp_path / "episodic.db"
    meeting_time = datetime(2026, 12, 14, 15, 30, tzinfo=UTC)

    meeting = MeetingAssistant("Sprint 4 Sync — api_key=sk-secret123456")
    meeting.add_utterance(
        speaker="Aman",
        channel="mic",
        text="I will benchmark SQLite WAL mode before Friday.",
        start_sec=0.0,
        end_sec=4.0,
    )
    meeting.add_utterance(
        speaker="Teammate",
        channel="system",
        text="Action: send the latency report to lead@example.com after profiling.",
        start_sec=4.5,
        end_sec=9.0,
    )

    facade = AuraMemoryFacade(
        personal_store=PersonalMemoryStore(personal_db),
        episodic_store=EpisodicMemoryStore(episodic_db),
    )
    try:
        bridge = MeetingMemoryBridge(facade, redact_pii=True)
        record = bridge.persist_meeting(
            meeting,
            timestamp=meeting_time,
            session_id="sprint-4-sync",
            project_name="aura-ai",
            extra_topics=("sqlite", "performance"),
            pin_action_items=True,
        )

        assert "sk-secret123456" not in record.summary_markdown
        assert "lead@example.com" not in record.summary_markdown
        assert "[REDACTED_CRED]" in record.summary_markdown
        assert "[REDACTED_EMAIL]" in record.summary_markdown
        assert len(record.action_items) == 2
        assert len(record.action_memories) == 2
        assert all(m.scope == MemoryScope.PROJECT for m in record.action_memories)
        assert all(m.category == MemoryCategory.ACTIVE_PROJECT for m in record.action_memories)
        assert all("lead@example.com" not in m.value for m in record.action_memories)
    finally:
        facade.personal.close()
        facade.episodes.close()

    reopened = AuraMemoryFacade(
        personal_store=PersonalMemoryStore(personal_db),
        episodic_store=EpisodicMemoryStore(episodic_db),
    )
    try:
        reopened_bridge = MeetingMemoryBridge(reopened)
        saved_actions = reopened_bridge.list_meeting_action_items(project_name="aura-ai")
        assert len(saved_actions) == 2

        bundle = reopened_bridge.recall_meeting_context(
            "benchmark SQLite WAL mode",
            project_name="aura-ai",
            reference_now=datetime(2026, 12, 15, 9, 0, tzinfo=UTC),
        )
        prompt_block = bundle.format_for_prompt()
        assert len(bundle.episodes) >= 1
        assert len(bundle.memories) >= 1
        assert "SQLite WAL mode" in prompt_block
        assert "lead@example.com" not in prompt_block
    finally:
        reopened.personal.close()
        reopened.episodes.close()


def test_persist_meeting_global_scope_and_empty_actions() -> None:
    meeting = MeetingAssistant("Weekly Lecture")
    meeting.add_utterance(
        speaker="Lecturer",
        channel="system",
        text="Today we reviewed AVL tree rotations and balance factors.",
        start_sec=0.0,
        end_sec=6.0,
    )

    facade = AuraMemoryFacade()
    try:
        bridge = MeetingMemoryBridge(facade)
        record = bridge.persist_meeting(
            meeting,
            timestamp=datetime(2026, 12, 14, 10, 0, tzinfo=UTC),
        )
        assert record.action_items == []
        assert record.action_memories == []

        bundle = bridge.recall_meeting_context(
            "AVL tree rotations",
            reference_now=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
        )
        assert len(bundle.episodes) >= 1
        assert "AVL tree rotations" in bundle.episodes[0].episode.content
    finally:
        facade.close()


def test_persist_meeting_global_action_uses_key_fact_category() -> None:
    meeting = MeetingAssistant("Personal Planning")
    meeting.add_utterance(
        speaker="Aman",
        channel="mic",
        text="Todo: organize project notes before Monday.",
        start_sec=0.0,
        end_sec=3.0,
    )

    facade = AuraMemoryFacade()
    try:
        bridge = MeetingMemoryBridge(facade)
        record = bridge.persist_meeting(
            meeting,
            timestamp=datetime(2026, 12, 14, 11, 0, tzinfo=UTC),
        )
        assert len(record.action_memories) == 1
        saved = record.action_memories[0]
        assert saved.scope == MemoryScope.GLOBAL
        assert saved.category == MemoryCategory.KEY_FACT
        assert len(bridge.list_meeting_action_items()) == 1
    finally:
        facade.close()
