"""Temporal and episodic recall combining semantic/keyword search and timestamps."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import uuid
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

try:
    from sqlalchemy import Column, String, Text, create_engine, select
    from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

    _HAS_SQLALCHEMY = True
except ImportError:  # pragma: no cover - fallback when sqlalchemy is not installed
    _HAS_SQLALCHEMY = False

_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+")
_WEEKDAYS: dict[str, int] = {
    "monday": 0,
    "tuesday": 1,
    "wednesday": 2,
    "thursday": 3,
    "friday": 4,
    "saturday": 5,
    "sunday": 6,
}


def _tokenize(text: str) -> list[str]:
    return [tok.lower() for tok in _TOKEN_RE.findall(text) if len(tok) > 1 or tok.isdigit()]


def _vectorize(tokens: Sequence[str], dims: int = 128) -> dict[int, float]:
    if not tokens:
        return {}
    vec: dict[int, float] = {}
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest, "little") % dims
        sign = 1.0 if (digest[0] & 1) == 0 else -1.0
        vec[idx] = vec.get(idx, 0.0) + sign
    norm = math.sqrt(sum(val * val for val in vec.values()))
    if norm > 0.0:
        for idx in list(vec.keys()):
            vec[idx] /= norm
    return vec


def _cosine(a: dict[int, float], b: dict[int, float]) -> float:
    if not a or not b:
        return 0.0
    if len(a) > len(b):
        a, b = b, a
    return sum(val * b.get(idx, 0.0) for idx, val in a.items())


def parse_timestamp(value: str | datetime) -> datetime:
    """Parse an ISO-8601 string or datetime into a timezone-aware datetime."""
    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _format_iso(dt: datetime) -> str:
    aware = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return aware.isoformat()


@dataclass(frozen=True, slots=True)
class TemporalWindow:
    """Date/time window resolved from a natural-language temporal query."""

    expression: str
    start: datetime
    end: datetime
    target_date: datetime | None = None

    def contains(self, ts: datetime) -> bool:
        aware = ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)
        start_utc = self.start.astimezone(UTC)
        end_utc = self.end.astimezone(UTC)
        aware_utc = aware.astimezone(UTC)
        return start_utc <= aware_utc <= end_utc


def resolve_temporal_expression(
    query: str,
    reference_now: datetime | None = None,
) -> TemporalWindow | None:
    """Resolve relative/named date phrases in a query into a concrete TemporalWindow."""
    now = reference_now if reference_now is not None else datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    tz = now.tzinfo or UTC
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    day_end = day_start + timedelta(days=1) - timedelta(microseconds=1)
    lower = query.lower()

    iso_match = re.search(r"\b(\d{4}-\d{2}-\d{2})\b", lower)
    if iso_match:
        d_parsed = datetime.strptime(iso_match.group(1), "%Y-%m-%d").replace(tzinfo=tz)
        return TemporalWindow(
            expression=iso_match.group(1),
            start=d_parsed,
            end=d_parsed + timedelta(days=1) - timedelta(microseconds=1),
            target_date=d_parsed,
        )

    if "today" in lower:
        return TemporalWindow(
            expression="today",
            start=day_start,
            end=day_end,
            target_date=day_start,
        )

    if "yesterday" in lower:
        y_start = day_start - timedelta(days=1)
        return TemporalWindow(
            expression="yesterday",
            start=y_start,
            end=y_start + timedelta(days=1) - timedelta(microseconds=1),
            target_date=y_start,
        )

    rel_days = re.search(r"\b(\d+)\s+days?\s+ago\b", lower)
    if rel_days:
        offset = int(rel_days.group(1))
        t_start = day_start - timedelta(days=offset)
        return TemporalWindow(
            expression=rel_days.group(0),
            start=t_start,
            end=t_start + timedelta(days=1) - timedelta(microseconds=1),
            target_date=t_start,
        )

    if "last week" in lower:
        this_week_monday = day_start - timedelta(days=day_start.weekday())
        last_monday = this_week_monday - timedelta(days=7)
        last_sunday_end = this_week_monday - timedelta(microseconds=1)
        return TemporalWindow(
            expression="last week",
            start=last_monday,
            end=last_sunday_end,
            target_date=last_monday + timedelta(days=3),
        )

    if "this week" in lower:
        this_monday = day_start - timedelta(days=day_start.weekday())
        return TemporalWindow(
            expression="this week",
            start=this_monday,
            end=this_monday + timedelta(days=7) - timedelta(microseconds=1),
            target_date=day_start,
        )

    weekday_match = re.search(
        r"\b(?:last|this|previous)?\s*"
        r"(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
        lower,
    )
    if weekday_match:
        expr = weekday_match.group(0).strip()
        target_wd = _WEEKDAYS[weekday_match.group(1)]
        delta_days = (day_start.weekday() - target_wd) % 7
        if delta_days == 0 and "last" in expr:
            delta_days = 7
        elif delta_days == 0 and "previous" in expr:
            delta_days = 7
        resolved_day = day_start - timedelta(days=delta_days)
        return TemporalWindow(
            expression=expr,
            start=resolved_day,
            end=resolved_day + timedelta(days=1) - timedelta(microseconds=1),
            target_date=resolved_day,
        )

    return None


@dataclass(slots=True)
class EpisodeRecord:
    """Single conversation turn, decision, or event anchored to a timestamp."""

    episode_id: str
    content: str
    timestamp: str
    role: str = "user"
    session_id: str = "default"
    project_name: str | None = None
    topics: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "episode_id": self.episode_id,
            "content": self.content,
            "timestamp": self.timestamp,
            "role": self.role,
            "session_id": self.session_id,
            "project_name": self.project_name,
            "topics": list(self.topics),
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> EpisodeRecord:
        raw_topics = payload.get("topics")
        raw_meta = payload.get("metadata")
        return cls(
            episode_id=str(payload.get("episode_id") or f"ep-{uuid.uuid4().hex[:10]}"),
            content=str(payload["content"]),
            timestamp=str(payload["timestamp"]),
            role=str(payload.get("role") or "user"),
            session_id=str(payload.get("session_id") or "default"),
            project_name=str(payload["project_name"]) if payload.get("project_name") else None,
            topics=[str(t) for t in raw_topics] if isinstance(raw_topics, list) else [],
            metadata=dict(raw_meta) if isinstance(raw_meta, Mapping) else {},
        )


@dataclass(frozen=True, slots=True)
class EpisodicRecallHit:
    """Scored episode returned by EpisodicRecallEngine."""

    episode: EpisodeRecord
    score: float
    lexical_score: float
    vector_score: float
    temporal_score: float
    in_temporal_window: bool


if _HAS_SQLALCHEMY:

    class _EpisodeBase(DeclarativeBase):
        pass

    class _EpisodeRow(_EpisodeBase):  # type: ignore[misc,valid-type]
        __tablename__ = "episodic_memories"

        episode_id = Column(String(64), primary_key=True)
        content = Column(Text, nullable=False)
        timestamp = Column(String(64), nullable=False, index=True)
        role = Column(String(32), nullable=False, default="user")
        session_id = Column(String(64), nullable=False, default="default", index=True)
        project_name = Column(String(128), nullable=True, index=True)
        topics_json = Column(Text, nullable=False, default="[]")
        metadata_json = Column(Text, nullable=False, default="{}")


class EpisodicMemoryStore:
    """SQLite/SQLAlchemy persistence store for timestamped conversation episodes."""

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
            _EpisodeBase.metadata.create_all(self._engine)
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
                CREATE TABLE IF NOT EXISTS episodic_memories (
                    episode_id TEXT PRIMARY KEY,
                    content TEXT NOT NULL,
                    timestamp TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user',
                    session_id TEXT NOT NULL DEFAULT 'default',
                    project_name TEXT,
                    topics_json TEXT NOT NULL DEFAULT '[]',
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            self._conn.commit()

    def _row_to_episode(self, row: Any) -> EpisodeRecord:
        return EpisodeRecord(
            episode_id=str(row.episode_id),
            content=str(row.content),
            timestamp=str(row.timestamp),
            role=str(row.role),
            session_id=str(row.session_id),
            project_name=str(row.project_name) if row.project_name is not None else None,
            topics=[str(t) for t in json.loads(row.topics_json or "[]")],
            metadata=dict(json.loads(row.metadata_json or "{}")),
        )

    def add_episode(
        self,
        content: str,
        timestamp: str | datetime,
        *,
        episode_id: str | None = None,
        role: str = "user",
        session_id: str = "default",
        project_name: str | None = None,
        topics: Sequence[str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> EpisodeRecord:
        """Persist a new timestamped conversation turn or decision record."""
        iso_ts = _format_iso(parse_timestamp(timestamp))
        ep = EpisodeRecord(
            episode_id=episode_id or f"ep-{uuid.uuid4().hex[:10]}",
            content=content.strip(),
            timestamp=iso_ts,
            role=role,
            session_id=session_id,
            project_name=project_name,
            topics=[str(t) for t in topics] if topics else [],
            metadata=dict(metadata) if metadata else {},
        )

        with self._lock:
            if _HAS_SQLALCHEMY and self._session_factory is not None:
                with Session(self._engine) as session:  # type: ignore[arg-type]
                    existing = session.get(_EpisodeRow, ep.episode_id)
                    if existing is None:
                        session.add(
                            _EpisodeRow(
                                episode_id=ep.episode_id,
                                content=ep.content,
                                timestamp=ep.timestamp,
                                role=ep.role,
                                session_id=ep.session_id,
                                project_name=ep.project_name,
                                topics_json=json.dumps(ep.topics),
                                metadata_json=json.dumps(ep.metadata, default=str),
                            )
                        )
                    else:
                        existing.content = ep.content
                        existing.timestamp = ep.timestamp
                        existing.role = ep.role
                        existing.session_id = ep.session_id
                        existing.project_name = ep.project_name
                        existing.topics_json = json.dumps(ep.topics)
                        existing.metadata_json = json.dumps(ep.metadata, default=str)
                    session.commit()
                    return ep

            if self._conn is None:  # pragma: no cover
                raise RuntimeError("SQLite connection is closed.")
            self._conn.execute(
                """
                INSERT INTO episodic_memories (
                    episode_id, content, timestamp, role, session_id,
                    project_name, topics_json, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(episode_id) DO UPDATE SET
                    content=excluded.content,
                    timestamp=excluded.timestamp,
                    role=excluded.role,
                    session_id=excluded.session_id,
                    project_name=excluded.project_name,
                    topics_json=excluded.topics_json,
                    metadata_json=excluded.metadata_json
                """,
                (
                    ep.episode_id,
                    ep.content,
                    ep.timestamp,
                    ep.role,
                    ep.session_id,
                    ep.project_name,
                    json.dumps(ep.topics),
                    json.dumps(ep.metadata, default=str),
                ),
            )
            self._conn.commit()
            return ep

    def list_episodes(
        self,
        *,
        project_name: str | None = None,
        session_id: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
    ) -> list[EpisodeRecord]:
        """List episodes filtered by project, session, or time bounds."""
        with self._lock:
            if _HAS_SQLALCHEMY and self._session_factory is not None:
                with Session(self._engine) as session:  # type: ignore[arg-type]
                    stmt = select(_EpisodeRow)
                    if project_name is not None:
                        stmt = stmt.where(_EpisodeRow.project_name == project_name)
                    if session_id is not None:
                        stmt = stmt.where(_EpisodeRow.session_id == session_id)
                    rows = session.scalars(stmt).all()
                    records = [self._row_to_episode(r) for r in rows]
            else:  # pragma: no cover
                if self._conn is None:
                    raise RuntimeError("SQLite connection is closed.")
                cur = self._conn.execute(
                    """
                    SELECT episode_id, content, timestamp, role, session_id,
                           project_name, topics_json, metadata_json
                    FROM episodic_memories
                    """
                )
                records = [
                    EpisodeRecord(
                        episode_id=str(r[0]),
                        content=str(r[1]),
                        timestamp=str(r[2]),
                        role=str(r[3]),
                        session_id=str(r[4]),
                        project_name=str(r[5]) if r[5] is not None else None,
                        topics=[str(t) for t in json.loads(r[6] or "[]")],
                        metadata=dict(json.loads(r[7] or "{}")),
                    )
                    for r in cur.fetchall()
                ]

        if project_name is not None:
            records = [ep for ep in records if ep.project_name == project_name]
        if session_id is not None:
            records = [ep for ep in records if ep.session_id == session_id]

        if start_time is not None or end_time is not None:
            s_utc = (
                start_time.astimezone(UTC)
                if start_time is not None
                else datetime.min.replace(tzinfo=UTC)
            )
            e_utc = (
                end_time.astimezone(UTC)
                if end_time is not None
                else datetime.max.replace(tzinfo=UTC)
            )
            filtered: list[EpisodeRecord] = []
            for ep in records:
                ep_utc = parse_timestamp(ep.timestamp).astimezone(UTC)
                if s_utc <= ep_utc <= e_utc:
                    filtered.append(ep)
            records = filtered

        records.sort(key=lambda ep: parse_timestamp(ep.timestamp).astimezone(UTC))
        return records

    def close(self) -> None:
        """Close underlying SQLite engine or connection."""
        with self._lock:
            if self._engine is not None:
                self._engine.dispose()
                self._engine = None
            if self._conn is not None:  # pragma: no cover
                self._conn.close()
                self._conn = None


class EpisodicRecallEngine:
    """Combines lexical + vector similarity with temporal window scoring for recall."""

    def __init__(
        self,
        store: EpisodicMemoryStore,
        *,
        semantic_weight: float = 0.25,
        lexical_weight: float = 0.45,
        temporal_weight: float = 0.30,
    ) -> None:
        self._store = store
        self._w_sem = semantic_weight
        self._w_lex = lexical_weight
        self._w_temp = temporal_weight

    def recall(
        self,
        query: str,
        *,
        top_k: int = 5,
        reference_now: datetime | None = None,
        project_name: str | None = None,
        explicit_window: TemporalWindow | None = None,
    ) -> list[EpisodicRecallHit]:
        """Rank episodes matching a query and any resolved or explicit temporal window."""
        window = explicit_window or resolve_temporal_expression(query, reference_now=reference_now)
        episodes = self._store.list_episodes(project_name=project_name)
        if not episodes:
            return []

        q_tokens = _tokenize(query)
        q_counts = Counter(q_tokens)
        q_vec = _vectorize(q_tokens)

        hits: list[EpisodicRecallHit] = []
        for ep in episodes:
            ep_text = f"{ep.content} {' '.join(ep.topics)}"
            ep_tokens = _tokenize(ep_text)
            ep_counts = Counter(ep_tokens)
            ep_vec = _vectorize(ep_tokens)

            if q_tokens and ep_tokens:
                overlap = sum(min(q_counts[t], ep_counts[t]) for t in q_counts)
                lex_score = min(1.0, overlap / max(1, len(q_tokens)))
                vec_score = max(0.0, _cosine(q_vec, ep_vec))
            else:
                lex_score = 0.0
                vec_score = 0.0

            ep_dt = parse_timestamp(ep.timestamp).astimezone(UTC)
            in_window = False
            if window is not None:
                in_window = window.contains(ep_dt)
                if in_window:
                    temp_score = 1.0
                else:
                    w_start = window.start.astimezone(UTC)
                    w_end = window.end.astimezone(UTC)
                    dist_sec = (
                        (w_start - ep_dt).total_seconds()
                        if ep_dt < w_start
                        else (ep_dt - w_end).total_seconds()
                    )
                    dist_days = max(0.0, dist_sec / 86400.0)
                    temp_score = math.exp(-dist_days / 7.0)
            else:
                temp_score = 0.5

            total_score = (
                (self._w_lex * lex_score) + (self._w_sem * vec_score) + (self._w_temp * temp_score)
            )

            if total_score > 0.0:
                hits.append(
                    EpisodicRecallHit(
                        episode=ep,
                        score=total_score,
                        lexical_score=lex_score,
                        vector_score=vec_score,
                        temporal_score=temp_score,
                        in_temporal_window=in_window,
                    )
                )

        hits.sort(key=lambda h: (h.score, 1 if h.in_temporal_window else 0), reverse=True)
        return hits[: max(1, top_k)]
