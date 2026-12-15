"""Unit tests for Slice 3.1: Hybrid Local RAG and incremental indexing."""

from __future__ import annotations

import time
from pathlib import Path

from aura.memory.hybrid_rag import HybridLocalRagIndex, IncrementalDirectoryWatcher


def test_hybrid_search_returns_file_and_line_citations(tmp_path: Path) -> None:
    doc = tmp_path / "architecture.md"
    lines = [
        "# AURA Architecture",
        "The planner decomposes tasks into a DAG.",
        "SQLite checkpoints persist long-running execution state.",
        "BM25 and vector hybrid search rank local notes.",
    ]
    doc.write_text("\n".join(lines) + "\n", encoding="utf-8")

    idx = HybridLocalRagIndex(chunk_lines=2, overlap_lines=0)
    stats = idx.index_directory(tmp_path)
    assert stats["indexed"] == 1
    assert idx.chunk_count == 2

    results = idx.search("SQLite checkpoints long-running execution", top_k=2)
    assert len(results) >= 1
    top = results[0]
    assert "checkpoints" in top.chunk.content.lower()
    assert top.citation.file_path == str(doc.resolve())
    assert top.citation.start_line >= 1
    assert top.citation.end_line >= top.citation.start_line
    assert "L" in top.citation.format_citation()


def test_incremental_updates_and_background_watcher(tmp_path: Path) -> None:
    note = tmp_path / "notes.py"
    note.write_text("def initial_fn():\n    return 'v1'\n", encoding="utf-8")

    idx = HybridLocalRagIndex(chunk_lines=10)
    watcher = IncrementalDirectoryWatcher(idx, tmp_path, poll_interval_sec=0.05)
    watcher.start()
    try:
        assert len(idx.search("initial_fn")) >= 1

        # Bump mtime & content to verify incremental re-index
        time.sleep(0.02)
        note.write_text(
            "def updated_handler():\n    return 'checkpoint_v2'\n",
            encoding="utf-8",
        )
        deadline = time.monotonic() + 1.5
        found = False
        while time.monotonic() < deadline:
            if idx.search("checkpoint_v2"):
                found = True
                break
            time.sleep(0.05)
        assert found is True
        assert idx.search("initial_fn") == []
    finally:
        watcher.stop()
