"""Unified facade combining HybridLocalRagIndex, PersonalMemoryStore, and EpisodicRecallEngine."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from aura.memory.episodic_recall import (
    EpisodeRecord,
    EpisodicMemoryStore,
    EpisodicRecallEngine,
    EpisodicRecallHit,
)
from aura.memory.hybrid_rag import HybridLocalRagIndex, RagSearchResult
from aura.memory.personal_memory import (
    MemoryCategory,
    MemoryEntry,
    MemoryScope,
    PersonalMemoryStore,
)


@dataclass(frozen=True, slots=True)
class UnifiedContextBundle:
    """Aggregated memory, document RAG, and episodic context for a prompt or task."""

    query: str
    memories: list[MemoryEntry] = field(default_factory=list)
    rag_hits: list[RagSearchResult] = field(default_factory=list)
    episodes: list[EpisodicRecallHit] = field(default_factory=list)

    def format_for_prompt(self) -> str:
        """Render a compact text block with citations, memory values, and episode timestamps."""
        sections: list[str] = []

        if self.memories:
            mem_lines = [
                f"- [{m.category.value} | {m.scope.value}] {m.key}: {m.value}"
                for m in self.memories
            ]
            sections.append("Personal Memory:\n" + "\n".join(mem_lines))

        if self.rag_hits:
            rag_lines = [
                f"- ({hit.citation.format_citation()}) {hit.chunk.content}" for hit in self.rag_hits
            ]
            sections.append("Local RAG Citations:\n" + "\n".join(rag_lines))

        if self.episodes:
            ep_lines = [
                f"- [{hit.episode.timestamp}] ({hit.episode.role}) {hit.episode.content}"
                for hit in self.episodes
            ]
            sections.append("Episodic Recall:\n" + "\n".join(ep_lines))

        return "\n\n".join(sections)


class AuraMemoryFacade:
    """Coordinates structured personal memory, hybrid local RAG, and episodic recall."""

    def __init__(
        self,
        *,
        rag_index: HybridLocalRagIndex | None = None,
        personal_store: PersonalMemoryStore | None = None,
        episodic_store: EpisodicMemoryStore | None = None,
        episodic_engine: EpisodicRecallEngine | None = None,
    ) -> None:
        self._owns_personal = personal_store is None
        self._owns_episodic = episodic_store is None

        self.rag = rag_index or HybridLocalRagIndex()
        self.personal = personal_store or PersonalMemoryStore(":memory:")
        self.episodes = episodic_store or EpisodicMemoryStore(":memory:")
        self.recall = episodic_engine or EpisodicRecallEngine(self.episodes)

    def index_directory(self, directory: Path | str, *, recursive: bool = True) -> dict[str, int]:
        """Incrementally index approved local files into the hybrid RAG index."""
        return self.rag.index_directory(directory, recursive=recursive)

    def record_turn(
        self,
        content: str,
        timestamp: str | datetime,
        *,
        role: str = "user",
        session_id: str = "default",
        project_name: str | None = None,
        topics: Sequence[str] | None = None,
        extract_memories: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> tuple[EpisodeRecord, list[MemoryEntry]]:
        """Save a conversation episode and optionally extract structured personal memories."""
        episode = self.episodes.add_episode(
            content,
            timestamp,
            role=role,
            session_id=session_id,
            project_name=project_name,
            topics=topics,
            metadata=metadata,
        )
        extracted: list[MemoryEntry] = []
        if extract_memories and role == "user":
            scope = MemoryScope.PROJECT if project_name else MemoryScope.GLOBAL
            extracted = self.personal.ingest_text(
                content,
                scope=scope,
                project_name=project_name,
                source=f"session:{session_id}",
            )
        return episode, extracted

    def build_context(
        self,
        query: str,
        *,
        project_name: str | None = None,
        reference_now: datetime | None = None,
        top_k_memories: int = 5,
        top_k_rag: int = 4,
        top_k_episodes: int = 4,
    ) -> UnifiedContextBundle:
        """Assemble personal memories, cited RAG chunks, and time-aware episodes."""
        global_mems = self.personal.list_memories(scope=MemoryScope.GLOBAL, query=query)
        if not global_mems:
            global_mems = self.personal.list_memories(scope=MemoryScope.GLOBAL, pinned_only=True)

        proj_mems: list[MemoryEntry] = []
        if project_name:
            proj_mems = self.personal.list_memories(
                scope=MemoryScope.PROJECT,
                project_name=project_name,
            )

        merged_mems: list[MemoryEntry] = []
        seen_ids: set[str] = set()
        for entry in proj_mems + global_mems:
            if entry.memory_id not in seen_ids:
                seen_ids.add(entry.memory_id)
                merged_mems.append(entry)

        rag_hits = self.rag.search(query, top_k=top_k_rag)
        ep_hits = self.recall.recall(
            query,
            top_k=top_k_episodes,
            reference_now=reference_now,
            project_name=project_name,
        )

        return UnifiedContextBundle(
            query=query,
            memories=merged_mems[: max(1, top_k_memories)],
            rag_hits=rag_hits,
            episodes=ep_hits,
        )

    def inspect_memories(
        self,
        *,
        category: MemoryCategory | None = None,
        scope: MemoryScope | None = None,
        project_name: str | None = None,
        pinned_only: bool = False,
    ) -> list[MemoryEntry]:
        """Expose inspector listing directly through the facade."""
        return self.personal.list_memories(
            category=category,
            scope=scope,
            project_name=project_name,
            pinned_only=pinned_only,
        )

    def close(self) -> None:
        """Close owned SQLite memory stores."""
        if self._owns_personal:
            self.personal.close()
        if self._owns_episodic:
            self.episodes.close()
