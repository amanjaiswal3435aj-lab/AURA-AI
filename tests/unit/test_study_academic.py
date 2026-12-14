"""Unit tests for Section 6 study_academic tools (Items 53, 55, 58, 59, 60)."""

from __future__ import annotations

import csv
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from aura.tools.study_academic import (
    FlashcardDraft,
    TranscriptSegment,
    create_study_academic_tools,
)


class FakeAudioBackend:
    def transcribe(
        self,
        audio_path: Path,
        *,
        model_size: str = "base",
        language: str | None = None,
    ) -> tuple[str, tuple[TranscriptSegment, ...]]:
        _ = (audio_path, model_size, language)
        return (
            "en",
            (
                TranscriptSegment(0.0, 5.2, "Welcome to AVL tree rotations."),
                TranscriptSegment(5.2, 12.0, "Left-right rotation restores balance."),
            ),
        )


@pytest.mark.asyncio
async def test_section6_study_academic_tools(tmp_path: Path) -> None:
    tools = {
        t.metadata.name: t
        for t in create_study_academic_tools(
            approved_directories=(tmp_path,),
            data_dir=tmp_path / "data",
            audio_backend=FakeAudioBackend(),
        )
    }
    assert len(tools) == 5

    # Item 53: SM-2 flashcards + active recall quiz + Anki CSV export
    fc = tools["manage_study_flashcards"]
    created = await fc.execute(
        fc.input_model(
            action="create_cards",
            deck_name="dsa",
            cards=(
                FlashcardDraft(
                    front="Time complexity of AVL search?",
                    back="O(log n)",
                    tags=("trees", "dsa"),
                ),
                FlashcardDraft(
                    front="What restores a Left-Right imbalance?",
                    back="Left rotation on child then right rotation on root",
                    tags=("trees",),
                ),
            ),
        )
    )
    assert created.total_cards == 2 and created.due_count == 2
    first_id = created.cards[0].card_id

    reviewed = await fc.execute(
        fc.input_model(action="review_card", deck_name="dsa", card_id=first_id, quality=5)
    )
    assert reviewed.cards[0].interval_days == 1 and reviewed.due_count == 1

    quiz = await fc.execute(fc.input_model(action="generate_quiz", deck_name="dsa", limit=2))
    assert len(quiz.quiz_prompts) == 2

    csv_file = tmp_path / "anki_dsa.csv"
    exported = await fc.execute(
        fc.input_model(action="export_csv", deck_name="dsa", export_path=str(csv_file))
    )
    assert exported.export_path == str(csv_file)
    with csv_file.open("r", encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == ["front", "back", "tags"] and len(rows) == 3

    # Item 55: Auto-sort lecture materials by subject (dry run + apply)
    dl_dir = tmp_path / "downloads"
    dl_dir.mkdir()
    (dl_dir / "unit2_lagrange_pde.txt").write_text(
        "Partial differential equations using Lagrange method.",
        encoding="utf-8",
    )
    (dl_dir / "avl_rotation_notes.md").write_text(
        "AVL and binary search tree algorithm balancing.",
        encoding="utf-8",
    )
    sorter = tools["sort_lecture_materials_by_subject"]
    preview = await sorter.execute(sorter.input_model(source_directory=str(dl_dir), dry_run=True))
    assert preview.scanned_count == 2 and preview.moved_count == 0

    applied = await sorter.execute(sorter.input_model(source_directory=str(dl_dir), dry_run=False))
    assert applied.moved_count == 2
    assert (dl_dir / "Mathematics" / "unit2_lagrange_pde.txt").exists()
    assert (dl_dir / "Data_Structures_Algorithms" / "avl_rotation_notes.md").exists()

    # Item 58: Progressive assignment & exam deadline tracker
    dl_tool = tools["track_academic_deadlines"]
    due_soon = (datetime.now(UTC) + timedelta(hours=20)).isoformat()
    added = await dl_tool.execute(
        dl_tool.input_model(
            action="add",
            title="DSA Lab 5",
            subject="DSA",
            kind="assignment",
            due_at_utc=due_soon,
        )
    )
    dl_id = added.deadlines[0].deadline_id
    rem1 = await dl_tool.execute(dl_tool.input_model(action="check_reminders"))
    assert len(rem1.triggered_reminders) == 1
    assert rem1.triggered_reminders[0].stage_hours == 24

    rem2 = await dl_tool.execute(dl_tool.input_model(action="check_reminders"))
    assert len(rem2.triggered_reminders) == 0

    done = await dl_tool.execute(dl_tool.input_model(action="complete", deadline_id=dl_id))
    assert done.deadlines[0].completed is True

    # Item 59: Timestamped local audio transcription
    audio_file = tmp_path / "lecture01.wav"
    audio_file.write_bytes(b"RIFF....WAVE")
    tr_tool = tools["transcribe_local_audio_lecture"]
    tr_res = await tr_tool.execute(tr_tool.input_model(audio_path=str(audio_file)))
    assert tr_res.segment_count == 2 and tr_res.detected_language == "en"
    transcript_text = Path(tr_res.output_path).read_text(encoding="utf-8")
    assert "[00:00 - 00:05]" in transcript_text
    assert "Left-right rotation restores balance." in transcript_text

    # Item 60: Personal wiki cross-link & backlink graph
    notes_dir = tmp_path / "wiki_notes"
    notes_dir.mkdir()
    (notes_dir / "bst_basics.md").write_text(
        "# BST Basics\nBinary search tree traversal recursion balancing #dsa\n",
        encoding="utf-8",
    )
    (notes_dir / "avl_trees.md").write_text(
        "# AVL Trees\nExtends [[bst_basics]] with tree rotation balancing #dsa\n",
        encoding="utf-8",
    )
    (notes_dir / "red_black.md").write_text(
        "# Red-Black Trees\nSelf-balancing binary search tree traversal #dsa\n",
        encoding="utf-8",
    )
    wiki_tool = tools["build_personal_wiki_graph"]
    w_res = await wiki_tool.execute(wiki_tool.input_model(notes_directory=str(notes_dir)))
    assert w_res.notes_indexed == 3
    assert w_res.explicit_links_count == 1
    assert w_res.suggested_links_count >= 2
    assert Path(w_res.graph_json_path).exists()
    assert w_res.index_markdown_path is not None and Path(w_res.index_markdown_path).exists()
    by_name = {n.note_name: n for n in w_res.notes}
    assert "avl_trees" in by_name["bst_basics"].backlinks
