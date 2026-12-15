"""Unit tests for Section 8 calendar/email and notes/knowledge sync connectors."""

from __future__ import annotations

from datetime import UTC, datetime

from aura.integrations.calendar_email import InboxMessage, ProductivityMailCalendarBridge
from aura.integrations.notes_sync import NotesKnowledgeSyncConnector, SyncedNoteRecord


def test_mail_calendar_triage_slots_and_brief() -> None:
    bridge = ProductivityMailCalendarBridge()
    messages = [
        InboxMessage("1", "advisor@example.com", "URGENT: Release sign-off today", "Please review"),
        InboxMessage("2", "peer@example.com", "Weekly sync", "Sharing slides"),
    ]
    triaged = bridge.triage_inbox(messages)
    assert [m.message_id for m in triaged["urgent"]] == ["1"]
    assert [m.message_id for m in triaged["normal"]] == ["2"]

    draft = bridge.draft_reply(messages[0], tone="direct")
    assert "URGENT: Release sign-off today" in draft

    day_start = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)
    day_end = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    busy = [
        (datetime(2026, 12, 16, 9, 30, tzinfo=UTC), datetime(2026, 12, 16, 10, 30, tzinfo=UTC)),
    ]
    slots = bridge.find_free_slots(
        window_start=day_start,
        window_end=day_end,
        busy_intervals=busy,
        duration_minutes=30,
    )
    assert len(slots) == 2

    brief = bridge.build_meeting_brief(
        title="Section 8 Review",
        attendees=["Aman"],
        agenda_points=["MCP registry", "Hybrid router"],
        prior_notes=["996 unit tests green"],
    )
    assert "Section 8 Review" in brief
    assert "996 unit tests green" in brief


def test_notes_bidirectional_sync() -> None:
    sync = NotesKnowledgeSyncConnector()
    local_rec = sync.push_note(
        "daily-2026-12-16",
        "Daily Note",
        "- [ ] Finish Section 8 connectors\nResearch summary here.",
        target="obsidian",
    )
    assert local_rec.tasks == ["- [ ] Finish Section 8 connectors"]

    merged = sync.sync_bidirectional(
        [
            SyncedNoteRecord(
                slug="daily-2026-12-16",
                title="Daily Note",
                content="- [ ] Finish Section 8 connectors\n- [ ] Add messaging bridge",
                target="notion",
                tasks=["- [ ] Add messaging bridge"],
            )
        ]
    )
    assert len(merged) == 1
    assert merged[0].tasks == [
        "- [ ] Finish Section 8 connectors",
        "- [ ] Add messaging bridge",
    ]
