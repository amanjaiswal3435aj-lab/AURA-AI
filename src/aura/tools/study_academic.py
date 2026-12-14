"""Section 6 study, academic & knowledge tools (Items 53, 55, 58, 59, 60)."""

from __future__ import annotations

import asyncio
import csv
import json
import logging
import re
import shutil
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

from pydantic import Field
from pypdf import PdfReader

from aura.tools.base import BaseTool, Tool
from aura.tools.contracts import (
    StrictToolModel,
    ToolCategory,
    ToolMetadata,
    ToolRiskLevel,
)
from aura.tools.exceptions import ToolExecutionError
from aura.tools.path_security import resolve_approved_path

_DEFAULT_SUBJECT_RULES: dict[str, tuple[str, ...]] = {
    "Mathematics": (
        "math",
        "calculus",
        "differential",
        "lagrange",
        "charpit",
        "matrix",
        "linear algebra",
        "discrete",
        "dstl",
        "probability",
    ),
    "Data_Structures_Algorithms": (
        "dsa",
        "algorithm",
        "binary search tree",
        "bst",
        "avl",
        "graph",
        "linked list",
        "sorting",
        "dynamic programming",
        "recursion",
    ),
    "Computer_Architecture_OS": (
        "architecture",
        "coa",
        "cpu",
        "cache",
        "pipeline",
        "operating system",
        "semaphore",
        "deadlock",
        "scheduling",
        "memory management",
    ),
    "Programming_Python": (
        "python",
        "fastapi",
        "pytest",
        "oop",
        "java",
        "cpp",
        "compiler",
        "programming",
        "lab manual",
    ),
    "Databases_Networks": (
        "dbms",
        "sql",
        "normalization",
        "transaction",
        "network",
        "tcp",
        "osi",
        "routing",
        "http",
    ),
    "AI_Machine_Learning": (
        "machine learning",
        "neural",
        "deep learning",
        "nlp",
        "llm",
        "artificial intelligence",
        "regression",
        "classification",
    ),
}

_AUDIO_EXTENSIONS = frozenset(
    {".mp3", ".wav", ".m4a", ".ogg", ".flac", ".aac", ".webm", ".opus", ".mp4"}
)
_STUDY_DOC_EXTENSIONS = frozenset({".pdf", ".txt", ".md", ".docx", ".pptx", ".ppt"})
_WIKILINK_RE = re.compile(r"\[\[([^\]|#]+)(?:[|#][^\]]*)?\]\]")
_HASHTAG_RE = re.compile(r"(?:^|\s)#([A-Za-z][A-Za-z0-9_-]{1,39})")
_TOKEN_RE = re.compile(r"[a-z][a-z0-9_]{3,}")
_STOPWORDS = frozenset(
    {
        "that",
        "this",
        "with",
        "from",
        "into",
        "your",
        "have",
        "will",
        "when",
        "where",
        "what",
        "which",
        "their",
        "there",
        "about",
        "using",
        "used",
        "also",
        "more",
        "than",
        "then",
        "some",
        "such",
        "each",
        "only",
        "very",
        "notes",
        "note",
        "lecture",
        "chapter",
        "section",
    }
)


def _slugify(value: str, fallback: str = "default") -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in value.strip())
    return cleaned.strip("_") or fallback


def _format_timestamp(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:02d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def _parse_iso_utc(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ToolExecutionError(f"Invalid ISO datetime '{raw}': {exc}") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


@dataclass(frozen=True)
class TranscriptSegment:
    start_seconds: float
    end_seconds: float
    text: str


@runtime_checkable
class AudioTranscriptionBackend(Protocol):
    """Injectable local audio transcription backend."""

    def transcribe(
        self,
        audio_path: Path,
        *,
        model_size: str = "base",
        language: str | None = None,
    ) -> tuple[str, tuple[TranscriptSegment, ...]]: ...


class FasterWhisperBackend:
    """Local faster-whisper transcription backend (decodes via bundled PyAV)."""

    def transcribe(
        self,
        audio_path: Path,
        *,
        model_size: str = "base",
        language: str | None = None,
    ) -> tuple[str, tuple[TranscriptSegment, ...]]:
        try:
            from faster_whisper import WhisperModel
        except ImportError as exc:
            raise ToolExecutionError("faster_whisper is not installed.") from exc

        model = WhisperModel(model_size, device="cpu", compute_type="int8")
        seg_iter, info = model.transcribe(str(audio_path), language=language, vad_filter=True)
        segments = tuple(
            TranscriptSegment(
                start_seconds=float(seg.start),
                end_seconds=float(seg.end),
                text=str(seg.text).strip(),
            )
            for seg in seg_iter
            if str(seg.text).strip()
        )
        detected = str(getattr(info, "language", "") or language or "unknown")
        return detected, segments


# ---------------------------------------------------------------------------
# Strict Input / Output Models
# ---------------------------------------------------------------------------


class FlashcardDraft(StrictToolModel):
    front: str = Field(min_length=1, max_length=600)
    back: str = Field(min_length=1, max_length=1200)
    tags: tuple[str, ...] = ()


class FlashcardRecord(StrictToolModel):
    card_id: str
    front: str
    back: str
    tags: tuple[str, ...] = ()
    repetitions: int = Field(ge=0)
    interval_days: int = Field(ge=0)
    ease_factor: float = Field(ge=1.3)
    due_at_utc: str


class ManageStudyFlashcardsInput(StrictToolModel):
    """Create, review (SM-2), quiz, or export spaced-repetition flashcards (Item 53)."""

    action: Literal["create_cards", "list_due", "review_card", "generate_quiz", "export_csv"]
    deck_name: str = Field(default="general", min_length=1, max_length=80)
    cards: tuple[FlashcardDraft, ...] = ()
    card_id: str | None = Field(default=None, min_length=1, max_length=64)
    quality: int | None = Field(default=None, ge=0, le=5)
    limit: int = Field(default=10, ge=1, le=50)
    export_path: str | None = Field(default=None, min_length=1, max_length=600)


class ManageStudyFlashcardsOutput(StrictToolModel):
    action: str
    deck_name: str
    total_cards: int = Field(ge=0)
    due_count: int = Field(ge=0)
    cards: tuple[FlashcardRecord, ...] = ()
    quiz_prompts: tuple[str, ...] = ()
    export_path: str | None = None
    detail: str


class SortLectureMaterialsInput(StrictToolModel):
    """Classify and sort downloaded lecture PDFs/notes into subject folders (Item 55)."""

    source_directory: str = Field(min_length=1, max_length=600)
    destination_directory: str | None = Field(default=None, min_length=1, max_length=600)
    dry_run: bool = True
    subject_rules: dict[str, tuple[str, ...]] | None = None
    unsorted_folder_name: str = Field(default="General_Unsorted", min_length=1, max_length=80)


class SortedLectureItem(StrictToolModel):
    source_path: str
    target_path: str
    subject: str
    matched_keyword: str | None = None
    moved: bool


class SortLectureMaterialsOutput(StrictToolModel):
    source_directory: str
    destination_directory: str
    dry_run: bool
    scanned_count: int = Field(ge=0)
    moved_count: int = Field(ge=0)
    items: tuple[SortedLectureItem, ...] = ()


class TrackAcademicDeadlinesInput(StrictToolModel):
    """Track assignments & exams with progressive reminder windows (Item 58)."""

    action: Literal["add", "list", "complete", "remove", "check_reminders"]
    deadline_id: str | None = Field(default=None, min_length=1, max_length=64)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    subject: str = Field(default="General", min_length=1, max_length=80)
    kind: Literal["assignment", "exam", "project", "lab"] = "assignment"
    due_at_utc: str | None = Field(default=None, min_length=10, max_length=40)
    reminder_hours_before: tuple[int, ...] = (168, 72, 24, 2)
    include_completed: bool = False


class AcademicDeadlineRecord(StrictToolModel):
    deadline_id: str
    title: str
    subject: str
    kind: str
    due_at_utc: str
    completed: bool
    reminder_hours_before: tuple[int, ...] = ()
    sent_reminder_hours: tuple[int, ...] = ()


class TriggeredReminder(StrictToolModel):
    deadline_id: str
    title: str
    subject: str
    kind: str
    due_at_utc: str
    stage_hours: int
    hours_remaining: float


class TrackAcademicDeadlinesOutput(StrictToolModel):
    action: str
    total_tracked: int = Field(ge=0)
    deadlines: tuple[AcademicDeadlineRecord, ...] = ()
    triggered_reminders: tuple[TriggeredReminder, ...] = ()
    detail: str


class TranscribeLocalAudioInput(StrictToolModel):
    """Transcribe a local lecture audio/voice memo to timestamped Markdown (Item 59)."""

    audio_path: str = Field(min_length=1, max_length=600)
    output_path: str | None = Field(default=None, min_length=1, max_length=600)
    model_size: Literal["tiny", "base", "small", "medium"] = "base"
    language: str | None = Field(default=None, min_length=2, max_length=12)


class TranscribeLocalAudioOutput(StrictToolModel):
    audio_path: str
    output_path: str
    detected_language: str
    segment_count: int = Field(ge=0)
    duration_seconds: float = Field(ge=0.0)
    preview: str = ""


class BuildPersonalWikiGraphInput(StrictToolModel):
    """Cross-link related local Markdown notes and build a backlink wiki index (Item 60)."""

    notes_directory: str = Field(min_length=1, max_length=600)
    write_index_file: bool = True
    min_shared_keywords: int = Field(default=2, ge=1, le=10)
    max_suggestions_per_note: int = Field(default=5, ge=1, le=20)


class WikiNoteSummary(StrictToolModel):
    note_name: str
    relative_path: str
    title: str
    tags: tuple[str, ...] = ()
    outgoing_links: tuple[str, ...] = ()
    backlinks: tuple[str, ...] = ()
    suggested_links: tuple[str, ...] = ()


class BuildPersonalWikiGraphOutput(StrictToolModel):
    notes_directory: str
    notes_indexed: int = Field(ge=0)
    explicit_links_count: int = Field(ge=0)
    suggested_links_count: int = Field(ge=0)
    orphan_notes: tuple[str, ...] = ()
    graph_json_path: str
    index_markdown_path: str | None = None
    notes: tuple[WikiNoteSummary, ...] = ()


# ---------------------------------------------------------------------------
# Tool Implementations
# ---------------------------------------------------------------------------


class ManageStudyFlashcardsTool(BaseTool[ManageStudyFlashcardsInput, ManageStudyFlashcardsOutput]):
    def __init__(self, approved_directories: Iterable[Path], data_dir: Path) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._decks_dir = data_dir / "study" / "flashcards"
        self._metadata = ToolMetadata(
            name="manage_study_flashcards",
            description=(
                "Create spaced-repetition flashcards (SM-2), log reviews, generate active-recall "
                "quizzes, and export decks to Anki-compatible CSV."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=20.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[ManageStudyFlashcardsInput]:
        return ManageStudyFlashcardsInput

    @property
    def output_model(self) -> type[ManageStudyFlashcardsOutput]:
        return ManageStudyFlashcardsOutput

    def _deck_file(self, deck_name: str) -> Path:
        return self._decks_dir / f"{_slugify(deck_name, 'general')}.json"

    def _load_deck(self, deck_name: str) -> list[FlashcardRecord]:
        path = self._deck_file(deck_name)
        if not path.exists():
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
        return [FlashcardRecord.model_validate(item) for item in raw.get("cards", [])]

    def _save_deck(self, deck_name: str, cards: list[FlashcardRecord]) -> None:
        self._decks_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "deck_name": deck_name,
            "updated_at_utc": datetime.now(UTC).isoformat(),
            "cards": [c.model_dump() for c in cards],
        }
        self._deck_file(deck_name).write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _run_sync(self, params: ManageStudyFlashcardsInput) -> ManageStudyFlashcardsOutput:
        now = datetime.now(UTC)
        now_iso = now.isoformat()
        cards = self._load_deck(params.deck_name)

        if params.action == "create_cards":
            if not params.cards:
                raise ToolExecutionError("'cards' must be non-empty for action='create_cards'.")
            created: list[FlashcardRecord] = []
            for draft in params.cards:
                rec = FlashcardRecord(
                    card_id=uuid.uuid4().hex[:10],
                    front=draft.front.strip(),
                    back=draft.back.strip(),
                    tags=tuple(t.strip() for t in draft.tags if t.strip()),
                    repetitions=0,
                    interval_days=0,
                    ease_factor=2.5,
                    due_at_utc=now_iso,
                )
                cards.append(rec)
                created.append(rec)
            self._save_deck(params.deck_name, cards)
            due_cnt = sum(1 for c in cards if _parse_iso_utc(c.due_at_utc) <= now)
            return ManageStudyFlashcardsOutput(
                action=params.action,
                deck_name=params.deck_name,
                total_cards=len(cards),
                due_count=due_cnt,
                cards=tuple(created),
                detail=f"Added {len(created)} flashcard(s) to deck '{params.deck_name}'.",
            )

        if params.action == "review_card":
            if not params.card_id or params.quality is None:
                raise ToolExecutionError("'card_id' and 'quality' (0-5) are required.")
            target_idx = next(
                (i for i, c in enumerate(cards) if c.card_id == params.card_id),
                None,
            )
            if target_idx is None:
                raise ToolExecutionError(f"Card '{params.card_id}' not found in deck.")
            c = cards[target_idx]
            q = params.quality
            if q < 3:
                reps = 0
                interval = 1
            else:
                reps = c.repetitions + 1
                if reps == 1:
                    interval = 1
                elif reps == 2:
                    interval = 6
                else:
                    interval = max(1, round(c.interval_days * c.ease_factor))
            new_ef = max(1.3, round(c.ease_factor + (0.1 - (5 - q) * (0.08 + (5 - q) * 0.02)), 3))
            next_due = (now + timedelta(days=interval)).isoformat()
            updated = FlashcardRecord(
                card_id=c.card_id,
                front=c.front,
                back=c.back,
                tags=c.tags,
                repetitions=reps,
                interval_days=interval,
                ease_factor=new_ef,
                due_at_utc=next_due,
            )
            cards[target_idx] = updated
            self._save_deck(params.deck_name, cards)
            due_cnt = sum(1 for item in cards if _parse_iso_utc(item.due_at_utc) <= now)
            return ManageStudyFlashcardsOutput(
                action=params.action,
                deck_name=params.deck_name,
                total_cards=len(cards),
                due_count=due_cnt,
                cards=(updated,),
                detail=f"Reviewed card '{c.card_id}' (q={q}): next due in {interval} day(s).",
            )

        if params.action == "list_due":
            due = [c for c in cards if _parse_iso_utc(c.due_at_utc) <= now]
            selected = due[: params.limit]
            return ManageStudyFlashcardsOutput(
                action=params.action,
                deck_name=params.deck_name,
                total_cards=len(cards),
                due_count=len(due),
                cards=tuple(selected),
                detail=f"{len(due)} card(s) currently due in deck '{params.deck_name}'.",
            )

        if params.action == "generate_quiz":
            ranked = sorted(
                cards,
                key=lambda c: (_parse_iso_utc(c.due_at_utc) > now, c.ease_factor),
            )[: params.limit]
            prompts = tuple(f"Q{idx + 1}: {c.front}" for idx, c in enumerate(ranked))
            due_cnt = sum(1 for c in cards if _parse_iso_utc(c.due_at_utc) <= now)
            return ManageStudyFlashcardsOutput(
                action=params.action,
                deck_name=params.deck_name,
                total_cards=len(cards),
                due_count=due_cnt,
                cards=tuple(ranked),
                quiz_prompts=prompts,
                detail=f"Generated {len(prompts)} active-recall quiz question(s).",
            )

        if not params.export_path:
            raise ToolExecutionError("'export_path' is required for action='export_csv'.")
        out_path = resolve_approved_path(params.export_path, self._approved_dirs, must_exist=False)
        if out_path.suffix.lower() != ".csv":
            raise ToolExecutionError("export_path must end with '.csv'.")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with out_path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["front", "back", "tags"])
            for c in cards:
                writer.writerow([c.front, c.back, " ".join(c.tags)])
        due_cnt = sum(1 for c in cards if _parse_iso_utc(c.due_at_utc) <= now)
        return ManageStudyFlashcardsOutput(
            action=params.action,
            deck_name=params.deck_name,
            total_cards=len(cards),
            due_count=due_cnt,
            export_path=str(out_path),
            detail=f"Exported {len(cards)} card(s) to Anki-compatible CSV '{out_path}'.",
        )

    async def execute(self, params: ManageStudyFlashcardsInput) -> ManageStudyFlashcardsOutput:
        return await asyncio.to_thread(self._run_sync, params)


class SortLectureMaterialsTool(BaseTool[SortLectureMaterialsInput, SortLectureMaterialsOutput]):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="sort_lecture_materials_by_subject",
            description=(
                "Inspect downloaded lecture PDFs and notes by filename and text content and sort "
                "them into subject-specific folders (supports dry_run preview)."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=45.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[SortLectureMaterialsInput]:
        return SortLectureMaterialsInput

    @property
    def output_model(self) -> type[SortLectureMaterialsOutput]:
        return SortLectureMaterialsOutput

    @staticmethod
    def _extract_snippet(file_path: Path) -> str:
        ext = file_path.suffix.lower()
        chunks = [file_path.stem.replace("_", " ").replace("-", " ")]
        try:
            if ext == ".pdf":
                reader = PdfReader(str(file_path))
                for page in reader.pages[:2]:
                    text = page.extract_text() or ""
                    if text:
                        chunks.append(text[:1500])
            elif ext in {".txt", ".md"}:
                chunks.append(file_path.read_text(encoding="utf-8", errors="ignore")[:2500])
        except Exception:
            logging.getLogger(__name__).debug("Suppressed non-fatal exception", exc_info=True)
        return " ".join(chunks).lower()

    @staticmethod
    def _unique_target(target_dir: Path, filename: str) -> Path:
        candidate = target_dir / filename
        if not candidate.exists():
            return candidate
        stem, suffix = candidate.stem, candidate.suffix
        idx = 1
        while True:
            nxt = target_dir / f"{stem}_{idx}{suffix}"
            if not nxt.exists():
                return nxt
            idx += 1

    def _run_sync(self, params: SortLectureMaterialsInput) -> SortLectureMaterialsOutput:
        src_dir = resolve_approved_path(
            params.source_directory,
            self._approved_dirs,
            must_exist=True,
        )
        if not src_dir.is_dir():
            raise ToolExecutionError(f"source_directory '{src_dir}' is not a directory.")

        if params.destination_directory:
            dest_dir = resolve_approved_path(
                params.destination_directory,
                self._approved_dirs,
                must_exist=False,
            )
        else:
            dest_dir = src_dir

        rules = params.subject_rules or _DEFAULT_SUBJECT_RULES
        items: list[SortedLectureItem] = []
        moved_count = 0

        files = sorted(
            f
            for f in src_dir.iterdir()
            if f.is_file() and f.suffix.lower() in _STUDY_DOC_EXTENSIONS
        )
        for file_path in files:
            haystack = self._extract_snippet(file_path)
            chosen_subject = _slugify(params.unsorted_folder_name, "General_Unsorted")
            matched_kw: str | None = None
            best_hits = 0
            for subj, keywords in rules.items():
                hits = [kw for kw in keywords if kw.lower() in haystack]
                if len(hits) > best_hits:
                    best_hits = len(hits)
                    chosen_subject = _slugify(subj, "General_Unsorted")
                    matched_kw = hits[0]

            subject_dir = dest_dir / chosen_subject
            target_path = self._unique_target(subject_dir, file_path.name)
            moved = False
            if not params.dry_run:
                subject_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(file_path), str(target_path))
                moved = True
                moved_count += 1

            items.append(
                SortedLectureItem(
                    source_path=str(file_path),
                    target_path=str(target_path),
                    subject=chosen_subject,
                    matched_keyword=matched_kw,
                    moved=moved,
                )
            )

        return SortLectureMaterialsOutput(
            source_directory=str(src_dir),
            destination_directory=str(dest_dir),
            dry_run=params.dry_run,
            scanned_count=len(files),
            moved_count=moved_count,
            items=tuple(items),
        )

    async def execute(self, params: SortLectureMaterialsInput) -> SortLectureMaterialsOutput:
        return await asyncio.to_thread(self._run_sync, params)


class TrackAcademicDeadlinesTool(
    BaseTool[TrackAcademicDeadlinesInput, TrackAcademicDeadlinesOutput]
):
    def __init__(self, data_dir: Path) -> None:
        self._store_path = data_dir / "study" / "deadlines.json"
        self._metadata = ToolMetadata(
            name="track_academic_deadlines",
            description=(
                "Track upcoming assignment deadlines and exam dates with progressive multi-stage "
                "reminders (e.g., 7d, 3d, 1d, 2h before due)."
            ),
            category=ToolCategory.SYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=False,
            retryable=False,
            timeout_seconds=15.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[TrackAcademicDeadlinesInput]:
        return TrackAcademicDeadlinesInput

    @property
    def output_model(self) -> type[TrackAcademicDeadlinesOutput]:
        return TrackAcademicDeadlinesOutput

    def _load_all(self) -> list[AcademicDeadlineRecord]:
        if not self._store_path.exists():
            return []
        raw = json.loads(self._store_path.read_text(encoding="utf-8"))
        return [AcademicDeadlineRecord.model_validate(x) for x in raw.get("deadlines", [])]

    def _save_all(self, records: list[AcademicDeadlineRecord]) -> None:
        self._store_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "updated_at_utc": datetime.now(UTC).isoformat(),
            "deadlines": [r.model_dump() for r in records],
        }
        self._store_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    def _run_sync(self, params: TrackAcademicDeadlinesInput) -> TrackAcademicDeadlinesOutput:
        now = datetime.now(UTC)
        records = self._load_all()

        if params.action == "add":
            if not params.title or not params.due_at_utc:
                raise ToolExecutionError("'title' and 'due_at_utc' are required for action='add'.")
            due_dt = _parse_iso_utc(params.due_at_utc)
            stages = tuple(sorted({h for h in params.reminder_hours_before if h > 0}, reverse=True))
            rec = AcademicDeadlineRecord(
                deadline_id=uuid.uuid4().hex[:10],
                title=params.title.strip(),
                subject=params.subject.strip(),
                kind=params.kind,
                due_at_utc=due_dt.isoformat(),
                completed=False,
                reminder_hours_before=stages,
                sent_reminder_hours=(),
            )
            records.append(rec)
            self._save_all(records)
            return TrackAcademicDeadlinesOutput(
                action="add",
                total_tracked=len(records),
                deadlines=(rec,),
                detail=f"Added {rec.kind} '{rec.title}' due {rec.due_at_utc}.",
            )

        if params.action == "list":
            filtered = [r for r in records if params.include_completed or not r.completed]
            filtered.sort(key=lambda r: _parse_iso_utc(r.due_at_utc))
            return TrackAcademicDeadlinesOutput(
                action="list",
                total_tracked=len(records),
                deadlines=tuple(filtered),
                detail=f"Listed {len(filtered)} deadline(s).",
            )

        if params.action == "complete":
            if not params.deadline_id:
                raise ToolExecutionError("'deadline_id' is required for action='complete'.")
            for idx, r in enumerate(records):
                if r.deadline_id == params.deadline_id:
                    updated = r.model_copy(update={"completed": True})
                    records[idx] = updated
                    self._save_all(records)
                    return TrackAcademicDeadlinesOutput(
                        action="complete",
                        total_tracked=len(records),
                        deadlines=(updated,),
                        detail=f"Marked deadline '{updated.title}' completed.",
                    )
            raise ToolExecutionError(f"Deadline '{params.deadline_id}' not found.")

        if params.action == "remove":
            if not params.deadline_id:
                raise ToolExecutionError("'deadline_id' is required for action='remove'.")
            remaining = [r for r in records if r.deadline_id != params.deadline_id]
            if len(remaining) == len(records):
                raise ToolExecutionError(f"Deadline '{params.deadline_id}' not found.")
            self._save_all(remaining)
            return TrackAcademicDeadlinesOutput(
                action="remove",
                total_tracked=len(remaining),
                detail=f"Removed deadline '{params.deadline_id}'.",
            )

        triggered: list[TriggeredReminder] = []
        changed = False
        for idx, rec in enumerate(records):
            if rec.completed:
                continue
            due_dt = _parse_iso_utc(rec.due_at_utc)
            hrs_left = (due_dt - now).total_seconds() / 3600.0
            if hrs_left < 0:
                continue
            sent = set(rec.sent_reminder_hours)
            due_stages = [h for h in rec.reminder_hours_before if hrs_left <= h and h not in sent]
            if due_stages:
                nearest_stage = min(due_stages)
                triggered.append(
                    TriggeredReminder(
                        deadline_id=rec.deadline_id,
                        title=rec.title,
                        subject=rec.subject,
                        kind=rec.kind,
                        due_at_utc=rec.due_at_utc,
                        stage_hours=nearest_stage,
                        hours_remaining=round(hrs_left, 2),
                    )
                )
                sent.update(due_stages)
                records[idx] = rec.model_copy(
                    update={"sent_reminder_hours": tuple(sorted(sent, reverse=True))}
                )
                changed = True

        if changed:
            self._save_all(records)

        return TrackAcademicDeadlinesOutput(
            action="check_reminders",
            total_tracked=len(records),
            deadlines=tuple(r for r in records if not r.completed),
            triggered_reminders=tuple(triggered),
            detail=f"Triggered {len(triggered)} progressive reminder(s).",
        )

    async def execute(self, params: TrackAcademicDeadlinesInput) -> TrackAcademicDeadlinesOutput:
        return await asyncio.to_thread(self._run_sync, params)


class TranscribeLocalAudioTool(BaseTool[TranscribeLocalAudioInput, TranscribeLocalAudioOutput]):
    def __init__(
        self,
        approved_directories: Iterable[Path],
        backend: AudioTranscriptionBackend,
    ) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._backend = backend
        self._metadata = ToolMetadata(
            name="transcribe_local_audio_lecture",
            description=(
                "Transcribe a local audio lecture or voice memo using faster-whisper into a "
                "timestamped, searchable Markdown transcript file."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=300.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[TranscribeLocalAudioInput]:
        return TranscribeLocalAudioInput

    @property
    def output_model(self) -> type[TranscribeLocalAudioOutput]:
        return TranscribeLocalAudioOutput

    def _run_sync(self, params: TranscribeLocalAudioInput) -> TranscribeLocalAudioOutput:
        audio = resolve_approved_path(params.audio_path, self._approved_dirs, must_exist=True)
        if not audio.is_file():
            raise ToolExecutionError(f"audio_path '{audio}' is not a file.")
        if audio.suffix.lower() not in _AUDIO_EXTENSIONS:
            raise ToolExecutionError(f"Unsupported audio format '{audio.suffix}'.")

        if params.output_path:
            out_path = resolve_approved_path(
                params.output_path,
                self._approved_dirs,
                must_exist=False,
            )
        else:
            out_path = audio.with_name(f"{audio.stem}_transcript.md")

        lang, segments = self._backend.transcribe(
            audio,
            model_size=params.model_size,
            language=params.language,
        )
        duration = max((s.end_seconds for s in segments), default=0.0)
        now_iso = datetime.now(UTC).isoformat()

        lines = [
            f"# Transcript: {audio.name}",
            "",
            f"- **Source:** `{audio.name}`",
            f"- **Language:** {lang}",
            f"- **Transcribed (UTC):** {now_iso}",
            f"- **Segments:** {len(segments)}",
            "",
            "## Timestamped Transcript",
            "",
        ]
        for seg in segments:
            ts = f"[{_format_timestamp(seg.start_seconds)} - {_format_timestamp(seg.end_seconds)}]"
            lines.append(f"- `{ts}` {seg.text}")

        out_path.parent.mkdir(parents=True, exist_ok=True)
        rendered = "\n".join(lines) + "\n"
        out_path.write_text(rendered, encoding="utf-8")

        preview_text = " ".join(s.text for s in segments)[:400]
        return TranscribeLocalAudioOutput(
            audio_path=str(audio),
            output_path=str(out_path),
            detected_language=lang,
            segment_count=len(segments),
            duration_seconds=round(duration, 2),
            preview=preview_text,
        )

    async def execute(self, params: TranscribeLocalAudioInput) -> TranscribeLocalAudioOutput:
        return await asyncio.to_thread(self._run_sync, params)


class BuildPersonalWikiGraphTool(
    BaseTool[BuildPersonalWikiGraphInput, BuildPersonalWikiGraphOutput]
):
    def __init__(self, approved_directories: Iterable[Path]) -> None:
        self._approved_dirs = tuple(approved_directories)
        self._metadata = ToolMetadata(
            name="build_personal_wiki_graph",
            description=(
                "Scan local Markdown/text notes, resolve [[wikilinks]] and backlinks, suggest "
                "topic cross-links, and generate a searchable personal wiki index."
            ),
            category=ToolCategory.FILESYSTEM,
            risk_level=ToolRiskLevel.LOCAL_WRITE,
            side_effects=True,
            idempotent=True,
            retryable=False,
            timeout_seconds=30.0,
        )

    @property
    def metadata(self) -> ToolMetadata:
        return self._metadata

    @property
    def input_model(self) -> type[BuildPersonalWikiGraphInput]:
        return BuildPersonalWikiGraphInput

    @property
    def output_model(self) -> type[BuildPersonalWikiGraphOutput]:
        return BuildPersonalWikiGraphOutput

    def _run_sync(self, params: BuildPersonalWikiGraphInput) -> BuildPersonalWikiGraphOutput:
        root = resolve_approved_path(params.notes_directory, self._approved_dirs, must_exist=True)
        if not root.is_dir():
            raise ToolExecutionError(f"notes_directory '{root}' is not a directory.")

        files = sorted(
            p
            for p in root.rglob("*")
            if p.is_file() and p.suffix.lower() in {".md", ".txt"} and p.name != "_WIKI_INDEX.md"
        )

        name_to_rel: dict[str, str] = {}
        titles: dict[str, str] = {}
        tags_map: dict[str, tuple[str, ...]] = {}
        outgoing: dict[str, set[str]] = {}
        keywords_map: dict[str, set[str]] = {}

        for fp in files:
            key = fp.stem.lower()
            name_to_rel[key] = str(fp.relative_to(root)).replace("\\", "/")
            text = fp.read_text(encoding="utf-8", errors="ignore")
            heading = next(
                (ln.lstrip("#").strip() for ln in text.splitlines() if ln.startswith("# ")),
                fp.stem,
            )
            titles[key] = heading
            tags_map[key] = tuple(sorted({m.lower() for m in _HASHTAG_RE.findall(text)}))
            raw_links = {m.strip().lower() for m in _WIKILINK_RE.findall(text) if m.strip()}
            outgoing[key] = raw_links
            toks = [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]
            top_kw = {w for w, _ in Counter(toks).most_common(25)}
            top_kw.update(tags_map[key])
            keywords_map[key] = top_kw

        all_keys = sorted(name_to_rel)
        backlinks: dict[str, set[str]] = {k: set() for k in all_keys}
        resolved_out: dict[str, list[str]] = {k: [] for k in all_keys}
        explicit_count = 0
        for src in all_keys:
            for dst in sorted(outgoing[src]):
                if dst in backlinks and dst != src:
                    resolved_out[src].append(dst)
                    backlinks[dst].add(src)
                    explicit_count += 1

        summaries: list[WikiNoteSummary] = []
        orphans: list[str] = []
        suggested_total = 0

        for src in all_keys:
            existing_neighbors = set(resolved_out[src]) | backlinks[src] | {src}
            scored: list[tuple[int, str]] = []
            for other in all_keys:
                if other in existing_neighbors:
                    continue
                shared = len(keywords_map[src] & keywords_map[other])
                if shared >= params.min_shared_keywords:
                    scored.append((shared, other))
            scored.sort(key=lambda pair: (-pair[0], pair[1]))
            suggestions = tuple(name for _, name in scored[: params.max_suggestions_per_note])
            suggested_total += len(suggestions)

            if not resolved_out[src] and not backlinks[src]:
                orphans.append(src)

            summaries.append(
                WikiNoteSummary(
                    note_name=src,
                    relative_path=name_to_rel[src],
                    title=titles[src],
                    tags=tags_map[src],
                    outgoing_links=tuple(resolved_out[src]),
                    backlinks=tuple(sorted(backlinks[src])),
                    suggested_links=suggestions,
                )
            )

        graph_path = root / "wiki_graph.json"
        graph_path.write_text(
            json.dumps(
                {
                    "generated_at_utc": datetime.now(UTC).isoformat(),
                    "notes_indexed": len(summaries),
                    "orphan_notes": orphans,
                    "notes": [s.model_dump() for s in summaries],
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        index_path_str: str | None = None
        if params.write_index_file:
            idx_path = root / "_WIKI_INDEX.md"
            md = ["# Personal Wiki Index", ""]
            for s in summaries:
                md.append(f"## [[{s.note_name}]] — {s.title}")
                md.append(f"- **File:** `{s.relative_path}`")
                if s.tags:
                    md.append(f"- **Tags:** {', '.join('#' + t for t in s.tags)}")
                if s.outgoing_links:
                    md.append(f"- **Links:** {', '.join(f'[[{x}]]' for x in s.outgoing_links)}")
                if s.backlinks:
                    md.append(f"- **Backlinks:** {', '.join(f'[[{x}]]' for x in s.backlinks)}")
                if s.suggested_links:
                    md.append(
                        f"- **Suggested Cross-Links:** "
                        f"{', '.join(f'[[{x}]]' for x in s.suggested_links)}"
                    )
                md.append("")
            idx_path.write_text("\n".join(md), encoding="utf-8")
            index_path_str = str(idx_path)

        return BuildPersonalWikiGraphOutput(
            notes_directory=str(root),
            notes_indexed=len(summaries),
            explicit_links_count=explicit_count,
            suggested_links_count=suggested_total,
            orphan_notes=tuple(orphans),
            graph_json_path=str(graph_path),
            index_markdown_path=index_path_str,
            notes=tuple(summaries),
        )

    async def execute(self, params: BuildPersonalWikiGraphInput) -> BuildPersonalWikiGraphOutput:
        return await asyncio.to_thread(self._run_sync, params)


def create_study_academic_tools(
    *,
    approved_directories: Iterable[Path],
    data_dir: Path,
    audio_backend: AudioTranscriptionBackend | None = None,
) -> tuple[Tool, ...]:
    """Create Section 6 study, academic & knowledge tools (Items 53, 55, 58, 59, 60)."""
    active_audio = audio_backend or FasterWhisperBackend()
    return (
        ManageStudyFlashcardsTool(approved_directories, data_dir),
        SortLectureMaterialsTool(approved_directories),
        TrackAcademicDeadlinesTool(data_dir),
        TranscribeLocalAudioTool(approved_directories, active_audio),
        BuildPersonalWikiGraphTool(approved_directories),
    )
