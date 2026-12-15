"""Unit tests for Slice 3.2: Structured Personal Memory Store and inspector operations."""

from __future__ import annotations

from pathlib import Path

from aura.memory.personal_memory import (
    MemoryCategory,
    MemoryScope,
    PersonalMemoryStore,
)


def test_extract_and_persist_scoped_memories(tmp_path: Path) -> None:
    db_path = tmp_path / "personal_memory.sqlite"
    store = PersonalMemoryStore(db_path)

    extracted = store.ingest_text(
        "I prefer Python 3.12 and ruff for linting. "
        "I am building AURA AI desktop assistant. "
        "Tarun is my friend.",
        scope=MemoryScope.GLOBAL,
    )
    assert len(extracted) >= 2

    proj_entries = store.ingest_text(
        "I prefer SQLite checkpoints for this workflow.",
        scope=MemoryScope.PROJECT,
        project_name="AURA AI",
    )
    assert len(proj_entries) == 1
    assert proj_entries[0].scope == MemoryScope.PROJECT
    assert proj_entries[0].project_name == "AURA AI"

    global_only = store.list_memories(scope=MemoryScope.GLOBAL)
    aura_only = store.list_memories(scope=MemoryScope.PROJECT, project_name="AURA AI")
    assert all(m.scope == MemoryScope.GLOBAL for m in global_only)
    assert len(aura_only) == 1
    assert "SQLite checkpoints" in aura_only[0].value
    store.close()


def test_pin_edit_and_forget_memory_entries(tmp_path: Path) -> None:
    db_path = tmp_path / "inspector_memory.sqlite"
    store = PersonalMemoryStore(db_path)

    created = store.ingest_text("I prefer dark mode in editors.")
    assert len(created) == 1
    mem_id = created[0].memory_id

    pinned = store.set_pinned(mem_id, True)
    assert pinned is not None and pinned.pinned is True

    edited = store.edit_memory(
        mem_id,
        value="Midnight Slate dark theme with high contrast",
        confidence=0.95,
        tags=["ui", "theme"],
    )
    assert edited is not None
    assert edited.value == "Midnight Slate dark theme with high contrast"
    assert edited.confidence == 0.95
    assert edited.tags == ["ui", "theme"]

    # Re-open from disk to confirm persistence
    store.close()
    reopened = PersonalMemoryStore(db_path)
    prefs = reopened.list_memories(category=MemoryCategory.PREFERENCE, pinned_only=True)
    assert len(prefs) == 1
    assert prefs[0].memory_id == mem_id

    assert reopened.forget(mem_id) is True
    assert reopened.get_memory(mem_id) is None
    assert reopened.forget(mem_id) is False
    reopened.close()
