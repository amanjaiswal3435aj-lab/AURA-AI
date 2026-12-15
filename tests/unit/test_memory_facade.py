"""Unit tests for AuraMemoryFacade combining RAG, personal memory, and episodic recall."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from aura.memory.episodic_recall import EpisodicMemoryStore
from aura.memory.facade import AuraMemoryFacade
from aura.memory.personal_memory import MemoryScope, PersonalMemoryStore


def test_facade_combines_memory_rag_and_temporal_episodes(tmp_path: Path) -> None:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    design_doc = docs_dir / "storage.md"
    design_doc.write_text(
        "# Storage Design\nSQLite WAL mode keeps local reads fast.\n",
        encoding="utf-8",
    )

    personal = PersonalMemoryStore(tmp_path / "personal.sqlite")
    episodes = EpisodicMemoryStore(tmp_path / "episodes.sqlite")
    facade = AuraMemoryFacade(personal_store=personal, episodic_store=episodes)

    try:
        facade.index_directory(docs_dir)
        tz = timezone(timedelta(hours=5, minutes=30))
        ref_now = datetime(2026, 12, 14, 23, 24, tzinfo=tz)

        facade.record_turn(
            "I prefer Python 3.12 and SQLite WAL mode for local persistence.",
            datetime(2026, 12, 8, 19, 0, tzinfo=tz),
            role="user",
            session_id="s-tuesday",
            project_name="AURA AI",
            topics=["database", "sqlite"],
        )

        bundle = facade.build_context(
            "What did we decide about SQLite last Tuesday?",
            project_name="AURA AI",
            reference_now=ref_now,
        )
        assert len(bundle.rag_hits) >= 1
        assert bundle.rag_hits[0].citation.file_path == str(design_doc.resolve())
        assert len(bundle.episodes) >= 1
        assert bundle.episodes[0].in_temporal_window is True

        prompt_block = bundle.format_for_prompt()
        assert "Local RAG Citations:" in prompt_block
        assert "Episodic Recall:" in prompt_block

        proj_mems = facade.inspect_memories(scope=MemoryScope.PROJECT, project_name="AURA AI")
        assert len(proj_mems) >= 1
    finally:
        personal.close()
        episodes.close()
