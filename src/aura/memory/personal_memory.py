"""Structured Personal Memory Store with extraction, scoping, and inspector edits."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

try:
    from sqlalchemy import Boolean, Column, Float, String, Text, create_engine, select
    from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

    _HAS_SQLALCHEMY = True
except ImportError:  # pragma: no cover - fallback when sqlalchemy is not installed
    _HAS_SQLALCHEMY = False


class MemoryCategory(StrEnum):
    """Structured memory categories for personal knowledge."""

    PREFERENCE = "preference"
    ROUTINE = "routine"
    CONTACT = "contact"
    ACTIVE_PROJECT = "active_project"
    KEY_FACT = "key_fact"


class MemoryScope(StrEnum):
    """Visibility scope for a personal memory record."""

    GLOBAL = "global"
    PROJECT = "project"


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


@dataclass(slots=True)
class MemoryEntry:
    """Single structured memory item with provenance, confidence, and timestamps."""

    memory_id: str
    category: MemoryCategory
    key: str
    value: str
    scope: MemoryScope = MemoryScope.GLOBAL
    project_name: str | None = None
    confidence: float = 0.8
    pinned: bool = False
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    source: str = "conversation"
    tags: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.confidence = max(0.0, min(1.0, float(self.confidence)))
        if self.scope == MemoryScope.GLOBAL:
            self.project_name = None
        elif self.project_name is not None:
            self.project_name = self.project_name.strip() or None

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "category": self.category.value,
            "key": self.key,
            "value": self.value,
            "scope": self.scope.value,
            "project_name": self.project_name,
            "confidence": self.confidence,
            "pinned": self.pinned,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "source": self.source,
            "tags": list(self.tags),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> MemoryEntry:
        raw_tags = payload.get("tags")
        scope_val = MemoryScope(str(payload.get("scope", MemoryScope.GLOBAL.value)))
        proj_val = payload.get("project_name")
        return cls(
            memory_id=str(payload.get("memory_id") or f"mem-{uuid.uuid4().hex[:10]}"),
            category=MemoryCategory(str(payload.get("category", MemoryCategory.KEY_FACT.value))),
            key=str(payload["key"]),
            value=str(payload["value"]),
            scope=scope_val,
            project_name=str(proj_val) if proj_val is not None else None,
            confidence=float(payload.get("confidence", 0.8)),
            pinned=bool(payload.get("pinned", False)),
            created_at=str(payload.get("created_at") or _utc_now_iso()),
            updated_at=str(payload.get("updated_at") or _utc_now_iso()),
            source=str(payload.get("source") or "conversation"),
            tags=[str(t) for t in raw_tags] if isinstance(raw_tags, list) else [],
        )


def extract_memory_candidates(
    text: str,
    *,
    scope: MemoryScope = MemoryScope.GLOBAL,
    project_name: str | None = None,
    source: str = "conversation",
) -> list[MemoryEntry]:
    """Extract structured memory candidates from natural-language statements."""
    cleaned = text.strip()
    if not cleaned:
        return []

    candidates: list[MemoryEntry] = []
    sentences = [seg.strip(" .") for seg in re.split(r"[.!?\n]+", cleaned) if seg.strip(" .")]

    for sent in sentences:
        lower = sent.lower()

        pref_match = re.search(
            r"\b(?:i prefer|my favorite|i like to use|i always use)\s+(.+)",
            sent,
            flags=re.IGNORECASE,
        )
        if pref_match:
            val = pref_match.group(1).strip()
            candidates.append(
                MemoryEntry(
                    memory_id=f"mem-{uuid.uuid4().hex[:10]}",
                    category=MemoryCategory.PREFERENCE,
                    key=f"pref_{re.sub(r'[^a-z0-9]+', '_', val.lower()).strip('_')[:32] or 'item'}",
                    value=val,
                    scope=scope,
                    project_name=project_name,
                    confidence=0.85,
                    source=source,
                )
            )
            continue

        routine_match = re.search(
            r"\b(?:every morning|every night|daily at|every weekday|routine)\b.*",
            sent,
            flags=re.IGNORECASE,
        )
        if routine_match or any(w in lower for w in ("morning", "night", "daily", "schedule")):
            if routine_match:
                candidates.append(
                    MemoryEntry(
                        memory_id=f"mem-{uuid.uuid4().hex[:10]}",
                        category=MemoryCategory.ROUTINE,
                        key=f"routine_{len(candidates) + 1}",
                        value=sent,
                        scope=scope,
                        project_name=project_name,
                        confidence=0.78,
                        source=source,
                    )
                )
                continue

        contact_match = re.search(
            r"\b([A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)\s+is\s+(?:my\s+)?"
            r"(friend|colleague|mentor|teammate|classmate|manager|brother|sister)",
            sent,
        )
        if contact_match:
            person = contact_match.group(1).strip()
            relation = contact_match.group(2).strip().lower()
            candidates.append(
                MemoryEntry(
                    memory_id=f"mem-{uuid.uuid4().hex[:10]}",
                    category=MemoryCategory.CONTACT,
                    key=f"contact_{re.sub(r'[^a-z0-9]+', '_', person.lower()).strip('_')}",
                    value=f"{person} ({relation})",
                    scope=MemoryScope.GLOBAL,
                    confidence=0.88,
                    source=source,
                )
            )
            continue

        proj_match = re.search(
            r"\b(?:working on|building|developing)\s+([A-Za-z0-9_ -]{2,48})",
            sent,
            flags=re.IGNORECASE,
        )
        if proj_match and any(
            k in lower for k in ("project", "app", "assistant", "system", "repo", "aura", "lens")
        ):
            proj_title = proj_match.group(1).strip()
            effective_scope = MemoryScope.PROJECT if project_name or proj_title else scope
            resolved_proj = project_name or proj_title
            proj_slug = re.sub(r"[^a-z0-9]+", "_", resolved_proj.lower()).strip("_")[:32]
            candidates.append(
                MemoryEntry(
                    memory_id=f"mem-{uuid.uuid4().hex[:10]}",
                    category=MemoryCategory.ACTIVE_PROJECT,
                    key=f"project_{proj_slug}",
                    value=proj_title,
                    scope=effective_scope,
                    project_name=resolved_proj,
                    confidence=0.84,
                    source=source,
                )
            )
            continue

        fact_match = re.search(
            r"\b(?:my name is|i am|i'm|born on|roll number is|admission number is)\s+(.+)",
            sent,
            flags=re.IGNORECASE,
        )
        if fact_match:
            val = fact_match.group(1).strip()
            key_prefix = re.sub(r"[^a-z0-9]+", "_", sent.lower()[:24]).strip("_") or "fact"
            candidates.append(
                MemoryEntry(
                    memory_id=f"mem-{uuid.uuid4().hex[:10]}",
                    category=MemoryCategory.KEY_FACT,
                    key=f"fact_{key_prefix}",
                    value=val,
                    scope=scope,
                    project_name=project_name,
                    confidence=0.9,
                    source=source,
                )
            )

    return candidates


if _HAS_SQLALCHEMY:

    class _MemoryBase(DeclarativeBase):
        pass

    class _MemoryRow(_MemoryBase):  # type: ignore[misc,valid-type]
        __tablename__ = "personal_memories"

        memory_id = Column(String(64), primary_key=True)
        category = Column(String(32), nullable=False, index=True)
        key = Column(String(128), nullable=False, index=True)
        value = Column(Text, nullable=False)
        scope = Column(String(16), nullable=False, index=True)
        project_name = Column(String(128), nullable=True, index=True)
        confidence = Column(Float, nullable=False, default=0.8)
        pinned = Column(Boolean, nullable=False, default=False)
        created_at = Column(String(40), nullable=False)
        updated_at = Column(String(40), nullable=False)
        source = Column(String(64), nullable=False, default="conversation")
        tags_json = Column(Text, nullable=False, default="[]")


class PersonalMemoryStore:
    """SQLite/SQLAlchemy store for structured personal memories and inspector edits."""

    def __init__(self, db_path: Path | str = ":memory:") -> None:
        self._db_path_str = str(db_path)
        self._path: Path | None = None if self._db_path_str == ":memory:" else Path(db_path)
        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._url = f"sqlite:///{self._path.as_posix()}"
        else:
            self._url = "sqlite:///:memory:"

        self._lock = threading.RLock()
        if _HAS_SQLALCHEMY:
            self._engine = create_engine(
                self._url,
                connect_args={"check_same_thread": False},
                future=True,
            )
            _MemoryBase.metadata.create_all(self._engine)
            self._session_factory = sessionmaker(
                bind=self._engine,
                expire_on_commit=False,
                future=True,
            )
            self._conn: sqlite3.Connection | None = None
        else:  # pragma: no cover
            self._engine = None
            self._session_factory = None
            target = ":memory:" if self._path is None else str(self._path)
            self._conn = sqlite3.connect(target, check_same_thread=False)
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS personal_memories (
                    memory_id TEXT PRIMARY KEY,
                    category TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    project_name TEXT,
                    confidence REAL NOT NULL DEFAULT 0.8,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'conversation',
                    tags_json TEXT NOT NULL DEFAULT '[]'
                )
                """
            )
            self._conn.commit()

    def _row_to_entry(self, row: Any) -> MemoryEntry:
        tags_raw = json.loads(row.tags_json or "[]")
        return MemoryEntry(
            memory_id=str(row.memory_id),
            category=MemoryCategory(str(row.category)),
            key=str(row.key),
            value=str(row.value),
            scope=MemoryScope(str(row.scope)),
            project_name=str(row.project_name) if row.project_name is not None else None,
            confidence=float(row.confidence),
            pinned=bool(row.pinned),
            created_at=str(row.created_at),
            updated_at=str(row.updated_at),
            source=str(row.source),
            tags=[str(t) for t in tags_raw] if isinstance(tags_raw, list) else [],
        )

    def upsert_memory(self, entry: MemoryEntry) -> MemoryEntry:
        """Insert or update a memory entry, deduplicating by (category, key, scope, project)."""
        entry.confidence = max(0.0, min(1.0, float(entry.confidence)))
        if entry.scope == MemoryScope.GLOBAL:
            entry.project_name = None
        entry.updated_at = _utc_now_iso()
        if not entry.created_at:
            entry.created_at = entry.updated_at

        with self._lock:
            if _HAS_SQLALCHEMY and self._session_factory is not None:
                with Session(self._engine) as session:  # type: ignore[arg-type]
                    existing = session.get(_MemoryRow, entry.memory_id)
                    if existing is None:
                        stmt = select(_MemoryRow).where(
                            _MemoryRow.category == entry.category.value,
                            _MemoryRow.key == entry.key,
                            _MemoryRow.scope == entry.scope.value,
                            _MemoryRow.project_name == entry.project_name,
                        )
                        existing = session.scalars(stmt).first()

                    if existing is None:
                        row = _MemoryRow(
                            memory_id=entry.memory_id,
                            category=entry.category.value,
                            key=entry.key,
                            value=entry.value,
                            scope=entry.scope.value,
                            project_name=entry.project_name,
                            confidence=entry.confidence,
                            pinned=entry.pinned,
                            created_at=entry.created_at,
                            updated_at=entry.updated_at,
                            source=entry.source,
                            tags_json=json.dumps(entry.tags),
                        )
                        session.add(row)
                        session.commit()
                        return self._row_to_entry(row)

                    entry.memory_id = str(existing.memory_id)
                    entry.created_at = str(existing.created_at)
                    existing.value = entry.value
                    existing.confidence = max(float(existing.confidence), entry.confidence)
                    existing.pinned = bool(existing.pinned) or entry.pinned
                    existing.updated_at = entry.updated_at
                    existing.source = entry.source
                    existing.tags_json = json.dumps(entry.tags)
                    session.commit()
                    return self._row_to_entry(existing)

            if self._conn is None:  # pragma: no cover
                raise RuntimeError("SQLite connection is closed.")
            cur = self._conn.execute(
                """
                SELECT memory_id, created_at, confidence, pinned
                FROM personal_memories
                WHERE memory_id = ?
                   OR (category = ? AND key = ? AND scope = ?
                       AND (project_name IS ? OR project_name = ?))
                """,
                (
                    entry.memory_id,
                    entry.category.value,
                    entry.key,
                    entry.scope.value,
                    entry.project_name,
                    entry.project_name,
                ),
            )
            found = cur.fetchone()
            if found is None:
                self._conn.execute(
                    """
                    INSERT INTO personal_memories (
                        memory_id, category, key, value, scope, project_name,
                        confidence, pinned, created_at, updated_at, source, tags_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        entry.memory_id,
                        entry.category.value,
                        entry.key,
                        entry.value,
                        entry.scope.value,
                        entry.project_name,
                        entry.confidence,
                        1 if entry.pinned else 0,
                        entry.created_at,
                        entry.updated_at,
                        entry.source,
                        json.dumps(entry.tags),
                    ),
                )
            else:
                entry.memory_id = str(found[0])
                entry.created_at = str(found[1])
                entry.confidence = max(float(found[2]), entry.confidence)
                entry.pinned = bool(found[3]) or entry.pinned
                self._conn.execute(
                    """
                    UPDATE personal_memories
                    SET value = ?, confidence = ?, pinned = ?, updated_at = ?,
                        source = ?, tags_json = ?
                    WHERE memory_id = ?
                    """,
                    (
                        entry.value,
                        entry.confidence,
                        1 if entry.pinned else 0,
                        entry.updated_at,
                        entry.source,
                        json.dumps(entry.tags),
                        entry.memory_id,
                    ),
                )
            self._conn.commit()
            return entry

    def ingest_text(
        self,
        text: str,
        *,
        scope: MemoryScope = MemoryScope.GLOBAL,
        project_name: str | None = None,
        source: str = "conversation",
    ) -> list[MemoryEntry]:
        """Extract and upsert structured memories from free-form text."""
        extracted = extract_memory_candidates(
            text,
            scope=scope,
            project_name=project_name,
            source=source,
        )
        return [self.upsert_memory(item) for item in extracted]

    def get_memory(self, memory_id: str) -> MemoryEntry | None:
        """Fetch a single memory entry by ID."""
        with self._lock:
            if _HAS_SQLALCHEMY and self._session_factory is not None:
                with Session(self._engine) as session:  # type: ignore[arg-type]
                    row = session.get(_MemoryRow, memory_id)
                    return self._row_to_entry(row) if row is not None else None
            if self._conn is None:  # pragma: no cover
                raise RuntimeError("SQLite connection is closed.")
            cur = self._conn.execute(
                """
                SELECT memory_id, category, key, value, scope, project_name,
                       confidence, pinned, created_at, updated_at, source, tags_json
                FROM personal_memories WHERE memory_id = ?
                """,
                (memory_id,),
            )
            rec = cur.fetchone()
            if rec is None:
                return None
            return MemoryEntry(
                memory_id=str(rec[0]),
                category=MemoryCategory(str(rec[1])),
                key=str(rec[2]),
                value=str(rec[3]),
                scope=MemoryScope(str(rec[4])),
                project_name=str(rec[5]) if rec[5] is not None else None,
                confidence=float(rec[6]),
                pinned=bool(rec[7]),
                created_at=str(rec[8]),
                updated_at=str(rec[9]),
                source=str(rec[10]),
                tags=[str(t) for t in json.loads(rec[11] or "[]")],
            )

    def list_memories(
        self,
        *,
        category: MemoryCategory | None = None,
        scope: MemoryScope | None = None,
        project_name: str | None = None,
        pinned_only: bool = False,
        query: str | None = None,
    ) -> list[MemoryEntry]:
        """Query memories with optional category, scope, project, pin, and text filters."""
        with self._lock:
            if _HAS_SQLALCHEMY and self._session_factory is not None:
                with Session(self._engine) as session:  # type: ignore[arg-type]
                    stmt = select(_MemoryRow)
                    if category is not None:
                        stmt = stmt.where(_MemoryRow.category == category.value)
                    if scope is not None:
                        stmt = stmt.where(_MemoryRow.scope == scope.value)
                    if project_name is not None:
                        stmt = stmt.where(_MemoryRow.project_name == project_name)
                    if pinned_only:
                        stmt = stmt.where(_MemoryRow.pinned.is_(True))
                    rows = session.scalars(stmt).all()
                    entries = [self._row_to_entry(r) for r in rows]
            else:  # pragma: no cover
                if self._conn is None:
                    raise RuntimeError("SQLite connection is closed.")
                cur = self._conn.execute(
                    """
                    SELECT memory_id, category, key, value, scope, project_name,
                           confidence, pinned, created_at, updated_at, source, tags_json
                    FROM personal_memories
                    """
                )
                entries = [
                    MemoryEntry(
                        memory_id=str(r[0]),
                        category=MemoryCategory(str(r[1])),
                        key=str(r[2]),
                        value=str(r[3]),
                        scope=MemoryScope(str(r[4])),
                        project_name=str(r[5]) if r[5] is not None else None,
                        confidence=float(r[6]),
                        pinned=bool(r[7]),
                        created_at=str(r[8]),
                        updated_at=str(r[9]),
                        source=str(r[10]),
                        tags=[str(t) for t in json.loads(r[11] or "[]")],
                    )
                    for r in cur.fetchall()
                ]

        if category is not None:
            entries = [e for e in entries if e.category == category]
        if scope is not None:
            entries = [e for e in entries if e.scope == scope]
        if project_name is not None:
            entries = [e for e in entries if e.project_name == project_name]
        if pinned_only:
            entries = [e for e in entries if e.pinned]
        if query and query.strip():
            q_low = query.strip().lower()
            entries = [
                e
                for e in entries
                if q_low in e.key.lower()
                or q_low in e.value.lower()
                or any(q_low in t.lower() for t in e.tags)
            ]

        entries.sort(
            key=lambda e: (1 if e.pinned else 0, e.confidence, e.updated_at),
            reverse=True,
        )
        return entries

    def set_pinned(self, memory_id: str, pinned: bool) -> MemoryEntry | None:
        """Pin or unpin a memory entry so it is prioritized in recall."""
        entry = self.get_memory(memory_id)
        if entry is None:
            return None
        entry.pinned = bool(pinned)
        return self.upsert_memory(entry)

    def edit_memory(
        self,
        memory_id: str,
        *,
        value: str | None = None,
        confidence: float | None = None,
        scope: MemoryScope | None = None,
        project_name: str | None = None,
        pinned: bool | None = None,
        tags: Sequence[str] | None = None,
    ) -> MemoryEntry | None:
        """Edit fields of an existing memory entry from the Memory Inspector."""
        entry = self.get_memory(memory_id)
        if entry is None:
            return None
        if value is not None:
            entry.value = value
        if confidence is not None:
            entry.confidence = max(0.0, min(1.0, float(confidence)))
        if scope is not None:
            entry.scope = scope
        if project_name is not None:
            entry.project_name = project_name
        if pinned is not None:
            entry.pinned = bool(pinned)
        if tags is not None:
            entry.tags = [str(t) for t in tags]

        entry.updated_at = _utc_now_iso()
        if entry.scope == MemoryScope.GLOBAL:
            entry.project_name = None

        with self._lock:
            if _HAS_SQLALCHEMY and self._session_factory is not None:
                with Session(self._engine) as session:  # type: ignore[arg-type]
                    row = session.get(_MemoryRow, memory_id)
                    if row is None:
                        return None
                    row.value = entry.value
                    row.confidence = entry.confidence
                    row.scope = entry.scope.value
                    row.project_name = entry.project_name
                    row.pinned = entry.pinned
                    row.updated_at = entry.updated_at
                    row.tags_json = json.dumps(entry.tags)
                    session.commit()
                    return self._row_to_entry(row)

            if self._conn is None:  # pragma: no cover
                raise RuntimeError("SQLite connection is closed.")
            self._conn.execute(
                """
                UPDATE personal_memories
                SET value = ?, confidence = ?, scope = ?, project_name = ?,
                    pinned = ?, updated_at = ?, tags_json = ?
                WHERE memory_id = ?
                """,
                (
                    entry.value,
                    entry.confidence,
                    entry.scope.value,
                    entry.project_name,
                    1 if entry.pinned else 0,
                    entry.updated_at,
                    json.dumps(entry.tags),
                    memory_id,
                ),
            )
            self._conn.commit()
            return entry

    def forget(self, memory_id: str) -> bool:
        """Permanently delete a memory entry by ID."""
        with self._lock:
            if _HAS_SQLALCHEMY and self._session_factory is not None:
                with Session(self._engine) as session:  # type: ignore[arg-type]
                    row = session.get(_MemoryRow, memory_id)
                    if row is None:
                        return False
                    session.delete(row)
                    session.commit()
                    return True
            if self._conn is None:  # pragma: no cover
                raise RuntimeError("SQLite connection is closed.")
            cur = self._conn.execute(
                "DELETE FROM personal_memories WHERE memory_id = ?",
                (memory_id,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def close(self) -> None:
        """Dispose underlying SQLite engine or connection."""
        with self._lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None
            if self._conn is not None:  # pragma: no cover
                self._conn.close()
                self._conn = None
