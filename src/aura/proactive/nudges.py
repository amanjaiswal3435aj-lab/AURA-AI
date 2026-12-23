"""Smart commitment detection, deadline tracking, and gentle pre-deadline nudges."""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4


class CommitmentStatus(StrEnum):
    """Lifecycle states for a tracked commitment or follow-up."""

    OPEN = "open"
    SNOOZED = "snoozed"
    COMPLETED = "completed"
    DISMISSED = "dismissed"


@dataclass(frozen=True)
class CommitmentRecord:
    """Persisted commitment extracted from chat or note text."""

    commitment_id: str
    text: str
    source: str
    due_at: datetime
    status: CommitmentStatus
    last_nudged_at: datetime | None
    snoozed_until: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class NudgeAlert:
    """Due or approaching deadline reminder ready for UI or tray delivery."""

    commitment_id: str
    text: str
    source: str
    due_at: datetime
    minutes_remaining: int
    overdue: bool
    message: str


_WEEKDAY_MAP = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_DEADLINE_TOKEN_RE = (
    r"(today|tomorrow|tonight|(?:next\s+)?(?:mon|tue|wed|thu|fri|sat|sun)(?:day)?"
    r"|in\s+\d+\s+(?:hour|hours|day|days))"
)

_COMMITMENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        rf"(?:i(?:'ll| will|'m going to)|need to|must|should|going to)\s+(.+?)\s+"
        rf"(?:by|before|on|due)\s+{_DEADLINE_TOKEN_RE}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"(?:follow up on|send|submit|finish|review|share|deliver)\s+(.+?)\s+"
        rf"(?:by|before|on)\s+{_DEADLINE_TOKEN_RE}",
        re.IGNORECASE,
    ),
)


def _resolve_deadline(token: str, now: datetime) -> datetime:
    cleaned = token.strip().lower()
    if cleaned in {"today", "tonight"}:
        return now.replace(hour=18, minute=0, second=0, microsecond=0)
    if cleaned == "tomorrow":
        target_day = now + timedelta(days=1)
        return target_day.replace(hour=10, minute=0, second=0, microsecond=0)

    rel_match = re.fullmatch(r"in\s+(\d+)\s+(hour|hours|day|days)", cleaned)
    if rel_match:
        amount = int(rel_match.group(1))
        unit = rel_match.group(2).lower()
        if unit.startswith("hour"):
            return now + timedelta(hours=amount)
        return now + timedelta(days=amount)

    wd_match = re.fullmatch(r"(?:next\s+)?([a-z]+)", cleaned)
    if wd_match and wd_match.group(1) in _WEEKDAY_MAP:
        target_wd = _WEEKDAY_MAP[wd_match.group(1)]
        days_ahead = (target_wd - now.weekday()) % 7
        if days_ahead == 0:
            days_ahead = 7
        target_dt = now + timedelta(days=days_ahead)
        return target_dt.replace(hour=17, minute=0, second=0, microsecond=0)

    return now + timedelta(days=1)


def extract_commitments(
    text: str,
    *,
    now: datetime | None = None,
    source: str = "chat",
) -> list[tuple[str, datetime, str]]:
    """Extract (commitment_summary, due_at, source) tuples from free text."""
    ref_time = now or datetime.now(UTC)
    found: list[tuple[str, datetime, str]] = []
    seen_texts: set[str] = set()

    for sentence in re.split(r"[\n.!?]+", text):
        s_clean = sentence.strip()
        if not s_clean:
            continue
        for pat in _COMMITMENT_PATTERNS:
            match = pat.search(s_clean)
            if not match:
                continue
            action_phrase = match.group(1).strip(" ,;:-")
            deadline_token = match.group(2).strip()
            due_at = _resolve_deadline(deadline_token, ref_time)
            summary = f"{action_phrase} (by {deadline_token})" if action_phrase else s_clean
            key = summary.lower()
            if key not in seen_texts:
                seen_texts.add(key)
                found.append((summary, due_at, source))
            break

    return found


class FollowUpTracker:
    """SQLite-backed commitment tracker with pre-deadline nudges and cooldowns."""

    def __init__(
        self,
        db_path: Path | str,
        *,
        clock: Callable[[], datetime] | None = None,
        nudge_cooldown_seconds: float = 3600.0,
    ) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._cooldown_seconds = max(0.0, float(nudge_cooldown_seconds))
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS commitments (
                    commitment_id TEXT PRIMARY KEY,
                    text TEXT NOT NULL,
                    source TEXT NOT NULL,
                    due_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    last_nudged_at TEXT,
                    snoozed_until TEXT,
                    created_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def add_commitment(
        self,
        text: str,
        due_at: datetime,
        *,
        source: str = "chat",
    ) -> CommitmentRecord:
        """Persist a new tracked commitment."""
        now = self._clock()
        rec = CommitmentRecord(
            commitment_id=f"cmt-{uuid4().hex[:10]}",
            text=text.strip(),
            source=source.strip() or "chat",
            due_at=due_at,
            status=CommitmentStatus.OPEN,
            last_nudged_at=None,
            snoozed_until=None,
            created_at=now,
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO commitments (
                    commitment_id, text, source, due_at, status,
                    last_nudged_at, snoozed_until, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec.commitment_id,
                    rec.text,
                    rec.source,
                    rec.due_at.isoformat(),
                    rec.status.value,
                    None,
                    None,
                    rec.created_at.isoformat(),
                ),
            )
            conn.commit()
        return rec

    def ingest_text(self, text: str, *, source: str = "chat") -> list[CommitmentRecord]:
        """Extract commitments from text and store them in SQLite."""
        now = self._clock()
        extracted = extract_commitments(text, now=now, source=source)
        return [
            self.add_commitment(summary, due_at, source=src) for summary, due_at, src in extracted
        ]

    def list_commitments(
        self,
        *,
        include_completed: bool = False,
    ) -> list[CommitmentRecord]:
        """Return persisted commitments ordered by due date."""
        query = "SELECT * FROM commitments"
        params: tuple[Any, ...] = ()
        if not include_completed:
            query += " WHERE status NOT IN (?, ?)"
            params = (CommitmentStatus.COMPLETED.value, CommitmentStatus.DISMISSED.value)
        query += " ORDER BY due_at ASC"

        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_record(r) for r in rows]

    def snooze_commitment(self, commitment_id: str, *, minutes: int = 120) -> CommitmentRecord:
        """Snooze a commitment until now + minutes."""
        now = self._clock()
        until = now + timedelta(minutes=max(1, minutes))
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE commitments
                SET status = ?, snoozed_until = ?
                WHERE commitment_id = ?
                """,
                (CommitmentStatus.SNOOZED.value, until.isoformat(), commitment_id),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM commitments WHERE commitment_id = ?",
                (commitment_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown commitment_id: {commitment_id}")
        return self._row_to_record(row)

    def complete_commitment(self, commitment_id: str) -> CommitmentRecord:
        """Mark a commitment as completed."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE commitments SET status = ? WHERE commitment_id = ?",
                (CommitmentStatus.COMPLETED.value, commitment_id),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM commitments WHERE commitment_id = ?",
                (commitment_id,),
            ).fetchone()
        if row is None:
            raise KeyError(f"Unknown commitment_id: {commitment_id}")
        return self._row_to_record(row)

    def collect_due_nudges(
        self,
        *,
        lead_window: timedelta = timedelta(hours=24),
    ) -> list[NudgeAlert]:
        """Return gentle reminders for commitments approaching or past their deadline."""
        now = self._clock()
        alerts: list[NudgeAlert] = []
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM commitments
                WHERE status IN (?, ?)
                ORDER BY due_at ASC
                """,
                (CommitmentStatus.OPEN.value, CommitmentStatus.SNOOZED.value),
            ).fetchall()

            for row in rows:
                rec = self._row_to_record(row)
                if rec.status == CommitmentStatus.SNOOZED and rec.snoozed_until:
                    if now < rec.snoozed_until:
                        continue
                    conn.execute(
                        "UPDATE commitments SET status = ?, snoozed_until = NULL "
                        "WHERE commitment_id = ?",
                        (CommitmentStatus.OPEN.value, rec.commitment_id),
                    )

                delta = rec.due_at - now
                if delta > lead_window:
                    continue

                if rec.last_nudged_at is not None:
                    elapsed = (now - rec.last_nudged_at).total_seconds()
                    if elapsed < self._cooldown_seconds:
                        continue

                minutes_rem = int(delta.total_seconds() // 60)
                overdue = delta.total_seconds() < 0
                if overdue:
                    due_fmt = rec.due_at.strftime("%a %H:%M")
                    msg = f"Overdue follow-up: {rec.text} (was due {due_fmt})."
                else:
                    msg = f"Upcoming follow-up in {max(1, minutes_rem)} min: {rec.text}."

                alerts.append(
                    NudgeAlert(
                        commitment_id=rec.commitment_id,
                        text=rec.text,
                        source=rec.source,
                        due_at=rec.due_at,
                        minutes_remaining=minutes_rem,
                        overdue=overdue,
                        message=msg,
                    )
                )
                conn.execute(
                    "UPDATE commitments SET last_nudged_at = ? WHERE commitment_id = ?",
                    (now.isoformat(), rec.commitment_id),
                )

            conn.commit()
        return alerts

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> CommitmentRecord:
        last_nudge_raw = row["last_nudged_at"]
        snooze_raw = row["snoozed_until"]
        return CommitmentRecord(
            commitment_id=str(row["commitment_id"]),
            text=str(row["text"]),
            source=str(row["source"]),
            due_at=datetime.fromisoformat(str(row["due_at"])),
            status=CommitmentStatus(str(row["status"])),
            last_nudged_at=datetime.fromisoformat(str(last_nudge_raw)) if last_nudge_raw else None,
            snoozed_until=datetime.fromisoformat(str(snooze_raw)) if snooze_raw else None,
            created_at=datetime.fromisoformat(str(row["created_at"])),
        )
