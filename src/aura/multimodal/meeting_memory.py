"""Persist MeetingAssistant summaries and action items into AuraMemoryFacade."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from aura.memory.episodic_recall import EpisodeRecord
from aura.memory.facade import AuraMemoryFacade, UnifiedContextBundle
from aura.memory.personal_memory import MemoryCategory, MemoryEntry, MemoryScope
from aura.multimodal.voice_vision import ActionItem, MeetingAssistant, redact_sensitive_text

_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify(text: str, *, max_len: int = 36) -> str:
    cleaned = _SLUG_RE.sub("_", text.strip().lower()).strip("_")
    return (cleaned[:max_len].rstrip("_")) or "item"


@dataclass(frozen=True, slots=True)
class PersistedMeetingRecord:
    """Result of saving a MeetingAssistant session into AuraMemoryFacade."""

    title: str
    session_id: str
    summary_markdown: str
    episode: EpisodeRecord
    action_items: list[ActionItem] = field(default_factory=list)
    action_memories: list[MemoryEntry] = field(default_factory=list)


class MeetingMemoryBridge:
    """Stores redacted meeting summaries and action items in AuraMemoryFacade."""

    def __init__(
        self,
        memory_facade: AuraMemoryFacade,
        *,
        redact_pii: bool = True,
    ) -> None:
        self._memory = memory_facade
        self.redact_pii = redact_pii

    def _clean(self, text: str) -> str:
        return redact_sensitive_text(text) if self.redact_pii else text

    def persist_meeting(
        self,
        meeting: MeetingAssistant,
        *,
        timestamp: str | datetime | None = None,
        session_id: str | None = None,
        project_name: str | None = None,
        extra_topics: Sequence[str] | None = None,
        pin_action_items: bool = False,
    ) -> PersistedMeetingRecord:
        """Persist a meeting summary as an episode and its action items as memories."""
        clean_title = self._clean(meeting.title.strip())
        if not clean_title:
            raise ValueError("Meeting title cannot be empty.")

        resolved_ts = timestamp if timestamp is not None else datetime.now(UTC)
        title_slug = _slugify(clean_title)
        resolved_session_id = session_id or f"meeting:{title_slug}"

        clean_summary = self._clean(meeting.render_markdown_summary())
        raw_actions = meeting.extract_action_items()
        clean_actions = [
            ActionItem(
                owner=self._clean(item.owner),
                task=self._clean(item.task),
                source_channel=item.source_channel,
            )
            for item in raw_actions
        ]

        speakers = sorted({self._clean(seg.speaker) for seg in meeting.segments})
        topics = ["meeting", title_slug]
        if extra_topics:
            for topic in extra_topics:
                normalized = topic.strip()
                if normalized and normalized not in topics:
                    topics.append(normalized)

        episode, _ = self._memory.record_turn(
            clean_summary,
            resolved_ts,
            role="assistant",
            session_id=resolved_session_id,
            project_name=project_name,
            topics=topics,
            extract_memories=False,
            metadata={
                "kind": "meeting_summary",
                "meeting_title": clean_title,
                "participants": speakers,
                "action_item_count": len(clean_actions),
            },
        )

        scope = MemoryScope.PROJECT if project_name else MemoryScope.GLOBAL
        category = MemoryCategory.ACTIVE_PROJECT if project_name else MemoryCategory.KEY_FACT
        action_memories: list[MemoryEntry] = []

        for idx, item in enumerate(clean_actions, start=1):
            owner_slug = _slugify(item.owner, max_len=20)
            mem_key = f"meeting_action:{title_slug}:{idx}:{owner_slug}"
            mem_value = f"[{clean_title}] {item.owner} ({item.source_channel}): {item.task}"
            entry = MemoryEntry(
                memory_id=f"mem_{_slugify(resolved_session_id, max_len=28)}_{idx}",
                category=category,
                key=mem_key,
                value=mem_value,
                scope=scope,
                project_name=project_name,
                confidence=0.95,
                source=f"meeting:{resolved_session_id}",
                pinned=pin_action_items,
                tags=["meeting", "action_item", title_slug],
            )
            saved = self._memory.personal.upsert_memory(entry)
            action_memories.append(saved)

        return PersistedMeetingRecord(
            title=clean_title,
            session_id=resolved_session_id,
            summary_markdown=clean_summary,
            episode=episode,
            action_items=clean_actions,
            action_memories=action_memories,
        )

    def recall_meeting_context(
        self,
        query: str,
        *,
        project_name: str | None = None,
        reference_now: datetime | None = None,
        top_k_memories: int = 5,
        top_k_episodes: int = 4,
    ) -> UnifiedContextBundle:
        """Query AuraMemoryFacade for saved meeting summaries and action items."""
        return self._memory.build_context(
            query,
            project_name=project_name,
            reference_now=reference_now,
            top_k_memories=top_k_memories,
            top_k_episodes=top_k_episodes,
        )

    def list_meeting_action_items(
        self,
        *,
        project_name: str | None = None,
    ) -> list[MemoryEntry]:
        """List all persisted meeting action items for a project or global scope."""
        scope = MemoryScope.PROJECT if project_name else MemoryScope.GLOBAL
        entries = self._memory.inspect_memories(scope=scope, project_name=project_name)
        return [entry for entry in entries if entry.key.startswith("meeting_action:")]
